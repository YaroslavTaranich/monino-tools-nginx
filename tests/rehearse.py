"""Local Docker only. Map synthetic registry digests to offline images."""
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess as sp
import sys
import tempfile
import time
from unittest.mock import patch
from observe import observe
from contextlib import nullcontext

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from bundle import APPS, FILES, REGISTRY, digest, seal, sha
from release import ensure_unused, adopt, rehearsal, Host, Release, cleanup, initialize, run, image_info

prefix = sys.argv[1]
assert re.fullmatch('monino-i2-[a-z0-9]+', prefix)
if not __debug__ or any(os.getenv(k) for k in ('DOCKER_HOST','DOCKER_CONTEXT','DOCKER_TLS_VERIFY')):
    sys.exit('Expected local Docker and enabled assertions')
assert run('docker','context','inspect','--format','{{.Endpoints.docker.Host}}').startswith('unix://')
scratch = tempfile.TemporaryDirectory(prefix='monino-i2-')
base = Path(scratch.name)
project = 'monino-i2-' + secrets.token_hex(10)
print('Temporary test project', project, flush=True)
host = Host(base,project,'infra' if '--infra' in sys.argv else 'nginx')
ensure_unused(host)
host.lock()
shutil.copyfile('tests/local.env',host.envfile)
refs = {}
host.resolve = lambda ref: refs.get(ref,ref)
migrations = {p.stem:digest(p) for p in Path('api/src/database/migrations').glob('[0-9]*.ts')
              if not p.name.endswith('.spec.ts')}


def make(changes=(), broken=False, extra=False):
    folder = Path(tempfile.mkdtemp(dir=base))
    for f in FILES:
        (folder / f).parent.mkdir(exist_ok=True)
        shutil.copy2(f,folder / f)
    compose = folder / 'docker-compose.yml'
    text = compose.read_text()
    images = {}
    for app in APPS:
        tag = prefix + '-' + app + (':b' if app in changes else ':a')
        ref = REGISTRY + app + '@sha256:' + sha(tag.encode())
        refs[ref] = tag
        images[app] = ref
        if app in changes:
            marker = '      com.moninotools.version: ${' + app.upper()
            text = text.replace(marker,'      test.config: "b"\n'+marker)
    compose.write_text(text)
    if broken:
        override = folder / 'docker-compose.verify.yml'
        if host.edge:
            override.write_text(override.read_text().replace('  admin:\n', '  admin:\n    command: ["sleep", "300"]\n'))
        else:
            override.write_text(override.read_text().replace('  admin:\n','  admin:\n    command: ["false"]\n'))
    history = dict(migrations)
    if extra:
        history['010-incompatible'] = '1'*64
    key = seal(folder,run('git','rev-parse','HEAD'),host.platform,images,history)
    dest = base / 'releases' / key
    dest.parent.mkdir(exist_ok=True)
    if not dest.exists():
        folder.rename(dest)
    return key


def reject(fn):
    try:
        fn()
    except (ValueError, OSError, sp.CalledProcessError):
        return
    raise AssertionError('Expected refusal')


def sql(query):
    return first.compose('exec','-T','postgres','psql','-XAtq','-v','ON_ERROR_STOP=1','-U','i2','-d','i2','-c',query)


def data():
    return sha((sql('SELECT row_to_json(t) FROM categories t ORDER BY id') +
                first.compose('exec','-T','api','sha256sum','/app/static/image/test.png','/app/static/new')).encode())


def compare(before, after, apps):
    assert {app for app in before if after[app] != before[app]} == set(apps)


def schedule():
    port = base / 'port'
    process = sp.Popen([sys.executable,'test-webdav-server.py',base / 'storage',port])
    try:
        for _ in range(50):
            if port.exists():
                break
            time.sleep(.1)
        local = dict(YANDEX_WEBDAV_USERNAME='fixture',YANDEX_WEBDAV_PASSWORD='test',
                     REMOTE_BACKUP_BASE_URL='http://127.0.0.1:'+str(int(port.read_text())))
        with patch('release.credentials',return_value=local):
            host.scheduled('backup')
            host.scheduled('backup-rotation-dry-run')
            host.scheduled('backup-restore-test')
        print('Both schedules and dry-run OK',flush=True)
    finally:
        process.terminate()
        process.wait()


def transition(key):
    old = base / 'old'
    old.mkdir()
    for f in ['VERSION','release.env','docker-compose.yml'] + [n for n in FILES if n.startswith('vhost.d/')]:
        (old / f).parent.mkdir(exist_ok=True)
        (old / f).write_bytes(sp.check_output(['git','show','bade4ca:'+f]))
    shutil.copyfile(host.envfile,old / '.env')
    label = 'a85a415cf7b1ec8b12cfdb633ed335b14b08b6ca'
    tag = prefix + '-user:old'
    labels = image_info(tag)['Config']['Labels']
    assert labels['org.opencontainers.image.revision'] == label
    assert labels['org.opencontainers.image.version'] == '2.1.0'
    env = {**first.env,'USER_IMAGE':tag,'USER_COMMIT':label,'USER_VERSION':'2.1.0',
           'RELEASE_VERSION':'2026.09.20.1'}
    previous = first.env
    first.env = env
    first.start('user')
    first.env = previous
    schema = host.state()['schema']
    host.link.unlink()
    host.link.symlink_to(old)
    adopt(host,key,schema)
    saved = host.state()['current']
    legacy = Release(host,saved,True)
    ids = legacy.live()
    host.switch('deploy',key)
    assert host.state()['previous'] == saved
    assert Release(host,key).live()['user'] != ids['user']
    host.switch('rollback')
    assert legacy.live()['postgres'] == ids['postgres']
    assert host.state()['current'] == saved and old.is_dir()
    print('Pinned legacy transition and rollback OK',flush=True)


def test():
    baseline = make()
    if host.edge:
        from rehearse_infra import exercise
        exercise(host, baseline, make, refs)
        return
    if '--verify' in sys.argv:
        rehearsal(host,baseline,'101')
        assert (base / ('verified-' + baseline)).is_file()
        assert (base / 'checks/101/cleaned.json').is_file()
        print('Isolated verify and owned cleanup OK')
        return
    global first
    first = Release(host,baseline)
    try:
        initialize(first)
        print('Fresh start, migrations, routes OK',flush=True)
        if '--legacy' in sys.argv:
            transition(baseline)
            return
        if '--negative' in sys.argv:
            before = first.live()
            new = make(['api'])
            path = base / 'releases' / new
            ref = json.loads((path / 'release.json').read_text())['images']['api']
            tag = refs[ref]
            refs[ref] = project+'-missing:unknown'
            reject(lambda:host.switch('deploy',new))
            refs[ref] = tag
            (path / 'docker-compose.yml').write_text('corrupt')
            reject(lambda:host.switch('deploy',new))
            active = base / 'checks/102'
            active.mkdir(parents=True)
            (active / 'owner.json').write_text(json.dumps(dict(run='102',status='active',project=project)))
            for number in ['102','103']:
                reject(lambda:cleanup(host,number))
            assert first.live() == before and host.state()['current'] == baseline
            assert not host.backups.exists()
            print('Missing image, corrupt bundle, active and foreign cleanup refused OK')
            return
        if '--quick' in sys.argv:
            return
        if '--schedule' in sys.argv:
            schedule()
        reject(lambda: host.switch('rollback'))
        reject(lambda: Host(base,project).lock())
        sql("INSERT INTO categories(name,label,title,description,html_title,html_description) VALUES ('new','new','new','new','new','new')")
        first.compose('exec','-T','api','sh','-c','echo fresh > /app/static/new')
        if '--persistence' in sys.argv:
            saved = data()
            pg = first.inspect('postgres')['postgres']
            mount, = [m for m in pg['Mounts'] if m['Destination']=='/var/lib/postgresql/data']
            volume, = json.loads(run('docker','volume','inspect',project+'_pgdata'))
            assert mount['Type']=='volume' and mount['Name']==volume['Name']
            assert (volume['Options'] or {}).get('type') != 'tmpfs'
            first.start('postgres')
            assert first.inspect('postgres')['postgres']['Id'] != pg['Id']
            assert data() == saved and first.schema() == host.state()['schema']
            first.probe()
            print('PostgreSQL recreated, schema and checksums OK',flush=True)
            first.backup()
            backup, = host.backups.iterdir()
            for name in ['postgres.dump','static-data.tar.gz']:
                damaged = base / ('bad-' + name)
                shutil.copytree(backup,damaged)
                (damaged/name).write_bytes(b'broken')
                reject(lambda: run('./verify-backup.sh',str(damaged),cwd=first.folder,env=first.env))
            print('Damaged archives rejected',flush=True)
        for apps in [('user',),('admin',),('api',),APPS]:
            before = first.live()
            key = make(apps)
            target = Release(host,key)
            monitor = observe(host, apps, prefix+'-postgres-1') if len(apps)==1 and '--measure' in sys.argv else nullcontext()
            with monitor:
                host.switch('deploy',key)
            after = target.live()
            compare(before,after,apps)
            host.switch('deploy',key)
            assert host.state()['previous'] == baseline and after == target.live()
            sql("UPDATE categories SET description=description||'x' WHERE name='new'")
            target.compose('exec','-T','api','sh','-c','echo fresh >> /app/static/new')
            saved = data()
            if len(apps) == 3:
                sql('CREATE TABLE drift(id int)')
                reject(lambda:host.switch('rollback'))
                sql('DROP TABLE drift')
                sql("""INSERT INTO "SequelizeMeta" VALUES ('010-unknown')""")
                reject(lambda:host.switch('rollback'))
                sql("""DELETE FROM "SequelizeMeta" WHERE name='010-unknown'""")
                assert after == target.live()
            host.switch('rollback')
            compare(after,first.live(),apps)
            assert data() == saved and host.state()['current'] == baseline
            print('Switch/replay/return', apps, 'OK',flush=True)
        before = first.live()
        reject(lambda:host.switch('deploy',make(extra=True)))
        reject(lambda:cleanup(host,'123'))
        assert before == first.live()
        reject(lambda:host.switch('deploy',make(['admin'],broken=True)))
        assert host.state()['current'] == baseline and not host.pending.exists()
        first.probe()
        target.start('admin')
        host.pending.write_text(json.dumps({'from':baseline,'to':target.key,'apps':['admin']}))
        reject(lambda:host.switch('deploy',target.key))
        host.switch('recover')
        assert data() == saved
        print('Failure recovery OK',flush=True)
    finally:
        first.compose('down','--volumes')


try:
    test()
except sp.CalledProcessError as exc:
    print('Failed step',exc.cmd[:6],exc.returncode)
    match = re.search(rb'Unexpected HTTP status [0-9]+ http://[a-z0-9./:-]+',exc.stderr)
    if match:
        print(match[0].decode())
    for key in [b'not found' ,b'permission denied',b'ECONNREFUSED',b'Error:',b'Cannot find module',
                b'Unexpected HTTP status',b'Gallery not rendered',b'unhealthy',b'no such service',b'unknown flag']:
        if key in exc.stderr:
            print(key.decode())
    raise
