"""Offline activation. Run a trusted copy from controller, never from incoming files."""
import fcntl
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess as sp
import sys
import tempfile

from bundle import APPS, FILES, HEX, check, digest, seal, sha, verify

BASE = Path('/root/monino-i2')
PROJECT = 'monino-tools-nginx'
FORWARD = 'Incompatible database or API. Stop, investigate and fix forward.'


def run(*args, **kwargs):
    return sp.run(args, check=True, stdout=sp.PIPE, stderr=sp.PIPE, **kwargs).stdout.decode().strip()


def image_info(ref):
    return json.loads(run('docker', 'image', 'inspect', ref))[0]


def platform():
    arch = run('docker', 'version', '--format', '{{.Server.Os}}/{{.Server.Arch}}')
    return arch


def space(base):
    for path in (base, Path('/var/lib/docker')):
        if path.exists():
            check(shutil.disk_usage(path).free > 2 * 1024**3 and os.statvfs(path).f_favail > 1000,
                  'Insufficient disk space or inodes')


def compatible(old, new):
    check(old.data['api_contract'] == new.data['api_contract']
          and old.data['migrations'] == new.data['migrations'], FORWARD)
    check(old.data['platform'] == new.data['platform'], 'Platform change')
    for name in FILES:
        if name.startswith('vhost.d/'):
            check(old.data['files'][name] == new.data['files'][name], 'Separate proxy maintenance required')


class Release:
    def __init__(self, host, key, legacy=False):
        check(re.fullmatch(HEX, key), 'Expected trusted release.json SHA-256')
        self.host, self.key = host, key
        self.folder = host.base / 'releases' / key
        self.data = verify(self.folder, key, legacy)
        check(self.data['platform'] == host.platform, 'Wrong platform')
        self.env = dict(PATH=os.environ['PATH'], HOME=os.environ['HOME'],
                        COMPOSE_PROJECT_NAME=host.project, COMPOSE_ENV_FILES=str(host.envfile),
                        COMPOSE_FILE=str(self.folder / 'docker-compose.yml'), **self.data['versions'])
        if host.test:
            self.env['COMPOSE_FILE'] += ':' + str(self.folder / 'docker-compose.verify.yml')
        self.ids = {}
        for app in APPS:
            ref = self.data['images'][app]
            image = host.resolve(ref)
            info = image_info(image)
            check(info['Os'] + '/' + info['Architecture'] == host.platform, 'Wrong image platform')
            labels = info['Config']['Labels']
            for field, suffix in [('revision','COMMIT'), ('version','VERSION')]:
                check(labels['org.opencontainers.image.' + field] == self.env[app.upper() + '_' + suffix],
                      'OCI mismatch for ' + app)
            if not self.data['legacy'] and ref == image:
                arg = dict(api='',admin='REACT_APP_API_URL=https://api.moninotools.ru',
                           user='NEXT_PUBLIC_API_URL=https://api.moninotools.ru/')[app]
                inputs = [self.env[app.upper() + '_COMMIT'],self.env[app.upper() + '_VERSION'],
                          arg,host.platform,'']
                check(labels.get('com.moninotools.inputs') == sha('\n'.join(inputs).encode()), 'Build inputs')
            self.ids[app] = info['Id']
            if self.data['legacy']:
                check(info['Id'] == ref, 'Legacy ID missing')
                image = host.saved_tag(ref)
                check(image_info(image)['Id'] == ref, 'Saved legacy image changed')
            self.env[app.upper() + '_IMAGE'] = image
        model = json.loads(self.compose('config', '--format', 'json'))
        self.services = model['services']
        check(model['name'] == host.project, 'Wrong project')
        for app in APPS:
            spec = self.services[app]
            check('build' not in spec and spec['image'] == self.env[app.upper() + '_IMAGE'], 'Image override')
        if host.test:
            check(set(self.services) == set(APPS) | {'postgres'} and model['networks']['app-network']['internal'],
                  'Unsafe test network')
            for spec in self.services.values():
                check(not spec.get('container_name') and not spec.get('ports')
                      and not spec['environment'].get('VIRTUAL_HOST')
                      and not spec['environment'].get('LETSENCRYPT_HOST'), 'Public test service')

    def compose(self, *args, **kwargs):
        return run('docker', 'compose', *args, cwd=self.folder, env=self.env, **kwargs)

    def script(self, name, **extra):
        return run('./' + name + '.sh', cwd=self.folder, env={**self.env, **extra})

    def inspect(self, *services):
        ids = self.compose('ps','-aq',*services).split()
        check(len(ids) == len(services), 'Missing or duplicate containers')
        items = json.loads(run('docker','inspect',*ids))
        return {i['Config']['Labels']['com.docker.compose.service']: i for i in items}

    def live(self, require_app_health=True):
        items = self.inspect('postgres', *APPS)
        for app, item in items.items():
            if app == 'postgres' or require_app_health:
                check(item['State']['Health']['Status'] == 'healthy', 'Unhealthy ' + app)
            check(set(item['NetworkSettings']['Networks']) == {self.host.project + '_app-network'}, 'Network drift')
            if app != 'postgres':
                check(item['Image'] == self.ids[app], 'Live image mismatch ' + app)
                labels = item['Config']['Labels']
                for k,v in self.services[app]['labels'].items():
                    if k != 'com.moninotools.release':
                        check(labels.get(k) == v, 'Live label mismatch ' + app)
                env = dict(pair.split('=',1) for pair in item['Config']['Env'])
                check(all(env.get(k) == v for k,v in self.services[app]['environment'].items()),
                      'Live configuration mismatch ' + app)
        for app, volume, dest in [('postgres','pgdata','/var/lib/postgresql/data'),('api','static-data','/app/static')]:
            check(any(m.get('Name') == self.host.project + '_' + volume and m['Destination'] == dest
                      for m in items[app]['Mounts']), 'Volume drift')
        return {k:v['Id'] for k,v in items.items()}

    def schema(self):
        def db(cmd):
            return self.compose('exec','-T','postgres','sh','-ec',cmd + ' -U "$POSTGRES_USER" -d "$POSTGRES_DB"')
        names = db("""psql -XAtq -v ON_ERROR_STOP=1 -c 'SELECT name FROM public."SequelizeMeta" ORDER BY name'""")
        check(names.splitlines() == sorted(self.data['migrations']), FORWARD)
        dump = db('pg_dump -s -O -x')
        return sha('\n'.join(line for line in dump.splitlines()
                             if not line.startswith(('\\restrict ', '\\unrestrict ', '-- Dumped '))).encode())

    def migrate(self):
        self.compose('run','--rm','--pull','never','--no-deps','-T','api','npm','run','migration:up')

    def start(self, app):
        self.compose('up','-d','--no-build','--pull','never','--no-deps','--force-recreate',
                     '--wait','--wait-timeout','180',app)

    def probe(self):
        self.live()
        self.compose('exec','-T','-e','PROBE_FIXTURE=' + ('1' if self.host.test else ''),
                     'api','node','-',input=(self.folder / 'probe.js').read_bytes())
        if not self.host.test:
            self.script('smoke-test', **credentials('SMOKE_'))

    def changed(self, other):
        def spec(rel, app):
            service = dict(rel.services[app])
            service['labels'] = {k:v for k,v in service['labels'].items() if k != 'com.moninotools.release'}
            return service
        return [a for a in APPS if spec(self,a) != spec(other,a)]

    def backup(self):
        self.script('create-backup', BACKUP_ROOT=str(self.host.backups))


def credentials(prefix):
    return {k:v for k,v in os.environ.items() if k.startswith(prefix)}


class Host:
    def __init__(self, base=BASE, project=PROJECT):
        self.base, self.project = base, project
        self.test = project != PROJECT
        check(not self.test or re.fullmatch(r'monino-i2-[a-f0-9]{20}', project), 'Test project')
        self.platform = platform()
        self.envfile = base / 'runtime.env' if self.test else base.parent / PROJECT / '.env'
        self.backups = base / 'backups' if self.test else base.parent / PROJECT / 'backups'
        self.link = base / 'current' if self.test else base.parent / 'monino-tools-current'
        self.pending = base / 'pending.json'
        self.resolve = lambda ref: ref

    def saved_tag(self, ref):
        return (self.project if self.test else 'monino-i2') + '-saved:' + ref[7:]

    def lock(self):
        self.fd = (self.base / 'lock').open('a')
        fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def state(self):
        dest = Path(os.readlink(self.link))
        check(dest.parent.parent == self.base / 'generations' and dest.name == 'current', 'Foreign current')
        state = json.loads((dest.parent / 'state.json').read_text())
        check(dest.resolve() == self.base.resolve() / 'releases' / state['current'], 'Pointer drift')
        check(digest(self.envfile) == state['env'], 'Runtime env changed. Review separately.')
        return state

    def commit(self, target, previous, schema):
        folder = self.base / 'generations' / secrets.token_hex(12)
        folder.mkdir(parents=True)
        state = dict(current=target.key, previous=previous, schema=schema, env=digest(self.envfile))
        (folder / 'state.json').write_text(json.dumps(state))
        (folder / 'current').symlink_to(target.folder)
        temp = self.link.with_name('.next-' + folder.name)
        temp.symlink_to(folder / 'current')
        temp.replace(self.link)

    def switch(self, action, key=None):
        state = self.state()
        current = Release(self, state['current'], True)
        previous = Release(self, state['previous'], True) if state['previous'] else None
        if action == 'recover':
            journal = json.loads(self.pending.read_text())
            check(state['current'] in [journal['from'],journal['to']], 'Journal mismatch')
            check(current.schema() == state['schema'], FORWARD)
            check(set(journal['apps']) <= set(APPS), 'Invalid recovery services')
            if state['current'] == journal['from']:
                for app in journal['apps']:
                    current.start(app)
            current.probe()
            self.pending.unlink()
            return
        check(not self.pending.exists(), 'Interrupted operation. Inspect and run recover.')
        if action == 'rollback':
            check(previous, 'No previous release')
            target = previous
        else:
            target = Release(self, key)
        compatible(current, target)
        current.live(require_app_health=action != 'rollback')
        check(current.schema() == state['schema'], FORWARD)
        if current.key == target.key:
            current.probe()
            return
        apps = target.changed(current)
        current.backup()
        space(self.base)
        temp = self.pending.with_suffix('.tmp')
        temp.write_text(json.dumps({'from':current.key, 'to':target.key, 'apps':apps}))
        temp.replace(self.pending)
        try:
            if action == 'deploy' and 'api' in apps:
                target.migrate()
            check(target.schema() == state['schema'], FORWARD)
            for app in apps:
                target.start(app)
            target.probe()
            check(target.schema() == state['schema'], FORWARD)
            self.commit(target, current.key, state['schema'])
        except Exception:
            self.switch('recover')
            raise
        self.pending.unlink()

    def scheduled(self, action):
        state = self.state()
        current = Release(self, state['current'], True)
        current.live(require_app_health=False)
        extra = credentials('YANDEX_WEBDAV_')
        if action == 'backup':
            with tempfile.TemporaryDirectory(dir=self.base) as staging:
                current.script('create-backup', BACKUP_ROOT=staging)
                backup, = Path(staging).iterdir()
                run('./upload-remote-backup.sh',str(backup),cwd=current.folder,
                    env=dict(current.env, REMOTE_BACKUP_ROTATION_APPLY='yes', **extra))
        elif action == 'backup-restore-test':
            env = current.services['postgres']['environment']
            current.script('test-remote-backup-restore', **env, **extra)
        else:
            print(current.script('rotate-remote-backups', **extra))


def initialize(target):
    check(target.host.test, 'Fixtures require an isolated project')
    target.compose('up','-d','--no-build','--pull','never','--wait','postgres')
    target.compose('run','--rm','--pull','never','--no-deps','-T','api','node','-',
                   input=(target.folder / 'fixture.js').read_bytes())
    target.migrate()
    target.compose('exec','-T','postgres','psql','-X','-v','ON_ERROR_STOP=1','-U','i2','-d','i2','-c',
                   "INSERT INTO tool_images(tool_id,storage_key,sort_order) VALUES(1,'image/gallery.png',1)")
    schema = target.schema()
    target.migrate()
    check(target.schema() == schema, FORWARD)
    for app in APPS:
        target.start(app)
    target.probe()
    target.host.commit(target,None,schema)
    return schema


def ticket(base, number):
    check(re.fullmatch('[1-9][0-9]{0,19}', number), 'Invalid verify ID')
    return base / 'checks' / number


def cleanup(host, number):
    folder = ticket(host.base,number)
    check(not folder.is_symlink() and folder.is_dir(), 'Unknown verify ID')
    record = json.loads((folder / 'owner.json').read_text())
    check(record['run'] == number and record['status'] == 'finished', 'Foreign or active verify')
    test = Host(folder,record['project'])
    check(test.test, 'Not a test')
    test.resolve = host.resolve
    target = Release(test,record['key'])
    check(not (folder / 'releases').is_symlink(), 'Foreign verify directory')
    for kind, names in [('volume',['pgdata','static-data']),('network',['app-network'])]:
        for name in names:
            resource = test.project + '_' + name
            matches = run('docker',kind,'ls','--format','{{.Name}}').splitlines()
            if resource in matches:
                obj = json.loads(run('docker',kind,'inspect',resource))[0]
                check(obj['Labels']['com.docker.compose.project'] == test.project, 'Foreign resource')
    for cid in run('docker','ps','-aq','--filter','label=com.docker.compose.project=' + test.project).split():
        obj = json.loads(run('docker','inspect',cid))[0]
        labels = obj['Config']['Labels']
        check(Path(labels['com.docker.compose.project.working_dir']).resolve() == target.folder.resolve()
              and not any(m['Type'] == 'bind' for m in obj['Mounts']), 'Foreign container')
    target.compose('down','--volumes')
    (folder / 'owner.json').rename(folder / 'cleaned.json')


def rehearsal(host, key, number):
    folder = ticket(host.base,number)
    folder.mkdir(parents=True)
    project = 'monino-i2-' + secrets.token_hex(10)
    test = Host(folder, project)
    test.resolve = host.resolve
    test.envfile.write_text('POSTGRES_USER=i2\nPOSTGRES_DB=i2\nPOSTGRES_PASSWORD=' + secrets.token_hex(24)
                            + '\nJWT_SECRET=' + secrets.token_hex(24)
                            + '\nADMIN_EMAIL=verify@example.invalid\nPGADMIN_EMAIL=verify@example.invalid\n'
                            'PGADMIN_PASSWORD=fixture\nTELEGRAM_BOT=\nTELEGRAM_CHAT_ID=\n')
    verify(host.base / 'releases' / key,key)
    shutil.copytree(host.base / 'releases' / key,folder / 'releases' / key)
    target = Release(test,key)
    for cmd in [['ps','-a'],['volume','ls'],['network','ls']]:
        check(not run('docker',*cmd,'-q','--filter','label=com.docker.compose.project=' + project),
              'Test project collision')
    record = dict(run=number,project=project,key=key,status='active')
    owner = folder / 'owner.json'
    owner.write_text(json.dumps(record))
    try:
        schema = initialize(target)
    finally:
        record['status'] = 'finished'
        owner.write_text(json.dumps(record))
        cleanup(host,number)
    (host.base / ('verified-' + key)).write_text(schema)


def adopt(host, key, schema):
    """Only the audited legacy baseline. Keep the old directory and its bind mounts."""
    target = Release(host,key)
    old = host.link.resolve(strict=True)
    check(host.link.is_symlink() and not (old / 'release.json').exists(), 'Already managed')
    check(digest(old / 'release.env') == 'd3fc3a9bedbc2cdb2b6076d8acbcdd9cb370aef11774a2ab2c84ec8276ee6ab3'
          and digest(old / 'docker-compose.yml') == 'cea6643cfbc7d797bf8018f671165b7cd6060cefc418de45e911512dd4fc39ed'
          and digest(old / '.env') == digest(host.envfile), 'Unaudited legacy configuration')
    check(target.env['API_COMMIT'] == 'eda129979926b3679e51774b28d38f4f0d984738', 'Adopt with baseline API')
    items = target.inspect(*APPS)
    ids = {app:items[app]['Image'] for app in APPS}
    folder = Path(tempfile.mkdtemp(dir=host.base / 'releases'))
    for name in FILES:
        src = old if name in ('VERSION','release.env') or name.startswith('vhost.d/') else target.folder
        (folder / name).parent.mkdir(exist_ok=True)
        shutil.copy2(src / name, folder / name)
    text = (old / 'docker-compose.yml').read_text()
    # Import application settings only. Never revive the former public pgAdmin route.
    safe = (target.folder / 'docker-compose.yml').read_text()
    text = (text[:text.index('\n  pgadmin:')] +
            safe[safe.index('\n  pgadmin:'):safe.index('\n  api:')] +
            text[text.index('\n  api:'):])
    for app, ref in ids.items():
        text, count = re.subn(r'  ' + app + r':\n    image: .*?\n    build:.*?(?=    environment:)',
                              '  ' + app + ':\n    image: ${' + app.upper() + '_IMAGE:?}\n    pull_policy: never\n',
                              text, flags=re.S)
        check(count == 1, 'Legacy conversion')
        tag = host.saved_tag(ref)
        if tag in (image_info(ref).get('RepoTags') or []):
            continue
        check(not run('docker','image','ls','-q',tag), 'Occupied legacy tag')
        run('docker','tag',ref,tag)
    (folder / 'docker-compose.yml').write_text(text)
    saved = seal(folder,'bade4ca4c4a2fc0137455de8026972f6cc1cae1c',host.platform,ids,
                 target.data['migrations'],True)
    dest = host.base / 'releases' / saved
    if not dest.exists():
        folder.rename(dest)
    legacy = Release(host,saved,True)
    compatible(legacy,target)
    legacy.probe()
    check(legacy.schema() == schema, FORWARD)
    legacy.backup()
    (host.base / 'legacy-path').write_text(str(old))
    host.commit(legacy,None,schema)


def main(action):
    os.umask(0o077)
    host = Host()
    host.lock()
    key = os.getenv('RELEASE_REF','')
    if action in ('deploy','verify','adopt'):
        space(host.base)
        check(re.fullmatch(HEX,key), 'Use a trusted manifest checksum')
        data = verify(host.base / 'releases' / key,key)
        check(data['platform'] == host.platform, 'Platform mismatch')
        if action == 'verify':
            for image in data['images'].values():
                run('docker','pull','--platform',host.platform,image)
            space(host.base)
            rehearsal(host,key,os.environ['RUN_ID'])
            return
        schema = (host.base / ('verified-' + key)).read_text()
        if action == 'adopt':
            adopt(host,key,schema)
            return
        check(host.state()['schema'] == schema, FORWARD)
    if action in ('deploy','rollback','recover'):
        space(host.base)
        host.switch(action,key)
    elif action == 'cleanup':
        cleanup(host,os.environ['CLEANUP_RUN_ID'])
    elif action in ('backup','backup-restore-test','backup-rotation-dry-run'):
        host.scheduled(action)
    else:
        raise ValueError('Unknown operation')


if __name__ == '__main__':
    try:
        main(sys.argv[1])
    except sp.CalledProcessError as error:
        sys.exit(f'Operation failed ({error.returncode}). Check local health, schema and pending.json.')
