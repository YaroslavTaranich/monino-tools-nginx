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
import time

from bundle import (APPS, BASE, FILES, HEX, PARALLEL, check, digest, instance_root,
                    private_path, seal, sha, verify)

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


# The restored installation predates the clean schema. Both fingerprints
# were measured with PostgreSQL 15.13 using Release.schema() normalization.
RESTORE_RELEASE = '0129d59fc50559f010e5536f3d40653ac07968f2eba5f6404cd738fd700a19e0'
RESTORE_INFRA = '16e95a2cd898b530c10cefd3e063cde3cde6eee0f94ff06e780e36ce892b17e5'
CLEAN_SCHEMA = '620bc6b4e38c77a5216053fedea7fbff9a4f52a9efa88f10d11f7ee0a085c65d'
RESTORED_SCHEMA = '21743a21d40f5ca38a268bb74ceae454a137e34ba023d1c2f44be63472d20edf'


def check_verified_schema(host, key, infra, verified, actual):
    # Only bridge the clean rehearsal to the audited parallel installation.
    # Never normalize state, rollback or recovery fingerprints.
    if host.parallel and (key, infra) == (RESTORE_RELEASE, RESTORE_INFRA):
        check(verified == CLEAN_SCHEMA and actual in (CLEAN_SCHEMA, RESTORED_SCHEMA), FORWARD)
    else:
        check(actual == verified, FORWARD)


def compatible(old, new):
    check(old.data['api_contract'] == new.data['api_contract']
          and old.data['migrations'] == new.data['migrations'], FORWARD)
    check(old.data['platform'] == new.data['platform'], 'Platform change')
    for name in FILES:
        if name.startswith('vhost.d/'):
            check(old.data['files'][name] == new.data['files'][name], 'Separate proxy maintenance required')


def fingerprint(mapping):
    return sha(json.dumps(mapping, sort_keys=True, separators=(',', ':')).encode())


def infra_ref(data, key, overlay):
    """Canonical fingerprint of the selected infra/v1 manifest."""
    check(not data['legacy'], 'Legacy imports require nginx')
    return fingerprint(dict(format='infra/v1', project=PROJECT, build_domain=None,
                            version=data['versions']['RELEASE_VERSION'], commit=data['root'],
                            config_sha256=fingerprint({**data['files'], 'release.json': key}),
                            schema_sha256=fingerprint(data['migrations']), override_sha256=digest(overlay),
                            images=data['images'], api=data['api_contract'], platform=data['platform']))


def private_config(env, labels):
    check(not any(k.startswith(('VIRTUAL_', 'LETSENCRYPT_', 'NGINX_PROXY_')) for k in env)
          and not any('nginx_proxy' in k or 'nginx-proxy' in k for k in labels), 'Proxy discovery')


MOUNTS = {'postgres': ('pgdata', '/var/lib/postgresql/data'), 'api': ('static-data', '/app/static')}


EGRESS = 'monino-user-egress'
EGRESS_SHA = '679e9dd6c606cd9e9ec7a33bcb33b09fcd3daf7bc200d97b15ce783995b0e775'


def egress_pin(base):
    overlay = base / 'compose.user-egress.yaml'
    pin = base / 'user-egress.id'
    if not any(os.path.lexists(p) for p in (overlay, pin)):
        return None
    for path in (overlay, pin):
        private_path(base, path)
        check(path.is_file(), 'Incomplete egress profile')
    network_id = pin.read_text().strip()
    check(re.fullmatch(HEX, network_id) and digest(overlay) == EGRESS_SHA, 'Invalid egress profile')
    return network_id


def check_egress(network, expected, project=PARALLEL):
    check(network['Name'] == EGRESS and network['Id'] == expected
          and network['Driver'] == 'bridge' and not network['Internal']
          and (network.get('Labels') or {}).get('taranich.purpose') == EGRESS,
          'Unexpected user egress network')
    peers = network.get('Containers') or {}
    check(len(peers) <= 1 and all(p['Name'] == project + '-user-1' for p in peers.values()),
          'Foreign egress endpoint')


def validate_model(host, model):
    project = host.project
    services = model['services']
    check(model['name'] == project, 'Wrong project')
    nets = model['networks']
    private = nets['app-network']
    check(private['name'] == project + '_app-network' and not private.get('external')
          and private['driver'] == 'bridge', 'Private network drift')
    if host.test:
        check(private.get('internal'), 'Unsafe test network')
    if host.edge or host.test:
        check(set(services) == {*APPS, 'postgres'}, 'Unexpected services')
    if host.edge:
        allowed = {'edge', 'app-network'}
        if getattr(host, 'egress_id', None):
            allowed.add('user-egress')
            outbound = nets.get('user-egress', {})
            check(outbound.get('name') == EGRESS and outbound.get('external') is True
                  and not outbound.get('ipam'), 'Wrong egress network')
        check(set(nets) == allowed and nets['edge']['external']
              and nets['edge']['name'] == host.edge, 'Wrong edge network')
        check(set(model['volumes']) == {'pgdata', 'static-data'}, 'Volume drift')
        for name, spec in model['volumes'].items():
            check(spec['name'] == project + '_' + name and not spec.get('external')
                  and not spec.get('driver_opts') and spec.get('driver','local') == 'local', 'Volume drift')
    for app in (*APPS, 'postgres'):
        spec = services[app]
        expected = {'app-network'}
        if host.edge and app != 'postgres':
            expected = {'edge', 'app-network'} if app == 'api' else {'edge'}
        if app == 'user' and getattr(host, 'egress_id', None):
            expected.add('user-egress')
        check(set(spec['networks']) == expected and not spec.get('network_mode'), 'Network drift')
        check(not spec.get('ports') and not spec.get('build'), 'Unexpected ports or build')
        if host.test or host.edge:
            check(not spec.get('container_name'), 'Fixed container name')
        if host.edge:
            private_config(spec['environment'], spec.get('labels', {}))
            check(int(spec.get('mem_limit', 0)) > 0 and spec.get('cpus', 0) > 0
                  and spec.get('logging', {}).get('driver') == 'local'
                  and set(spec['logging'].get('options', {})) == {'max-size', 'max-file'},
                  'Missing resource limits')
            if app != 'postgres':
                check(spec['networks']['edge'].get('aliases') == ['monino-' + app], 'Alias drift')
            mounts = [(m['source'], m['target']) for m in spec.get('volumes', [])
                      if m['type'] == 'volume' and not m.get('read_only')]
            check(len(mounts) == len(spec.get('volumes', []))
                  and mounts == ([MOUNTS[app]] if app in MOUNTS else []), 'Volume drift')
        elif host.test:
            check(not spec['environment'].get('VIRTUAL_HOST')
                  and not spec['environment'].get('LETSENCRYPT_HOST'), 'Public test service')


class Release:
    def __init__(self, host, key, legacy=False, infra=None):
        check(re.fullmatch(HEX, key), 'Expected trusted release.json SHA-256')
        self.host, self.key = host, key
        self.folder = host.base / 'releases' / key
        if host.parallel:
            private_path(host.base, self.folder)
        self.data = verify(self.folder, key, legacy and not host.parallel)
        check(self.data['platform'] == host.platform, 'Wrong platform')
        self.env = dict(PATH=os.environ['PATH'], HOME=os.environ['HOME'],
                        COMPOSE_PROJECT_NAME=host.project, COMPOSE_ENV_FILES=str(host.envfile),
                        COMPOSE_FILE=str(self.folder / 'docker-compose.yml'), **self.data['versions'])
        if host.test and not host.edge:
            self.env['COMPOSE_FILE'] += ':' + str(self.folder / 'docker-compose.verify.yml')
        self.infra = infra
        if host.edge:
            check(isinstance(infra, str) and re.fullmatch(HEX, infra), 'Expected infra/v1 fingerprint')
            self.overlay = host.base / 'infra' / infra / 'compose.infra.yaml'
            if host.parallel:
                private_path(host.base, self.overlay)
            self.env['EDGE_NETWORK'] = host.edge
            self.env['COMPOSE_FILE'] += ':' + str(self.overlay)
            if getattr(host, 'egress_id', None):
                self.env['COMPOSE_FILE'] += ':' + str(host.base / 'compose.user-egress.yaml')
            if host.test:
                # Apply isolation last. Empty discovery variables would undo !reset.
                self.isolation = host.base / ('verify-' + key + '.yml')
                self.isolation_bytes = b''.join(line for line in
                    (self.folder / 'docker-compose.verify.yml').read_bytes().splitlines(True)
                    if not line.strip().startswith((b'VIRTUAL_HOST:', b'LETSENCRYPT_HOST:')))
                if not self.isolation.exists():
                    with self.isolation.open('xb') as stream:
                        stream.write(self.isolation_bytes)
                self.env['COMPOSE_FILE'] += ':' + str(self.isolation)
        else:
            check(infra is None, 'Unexpected Infra configuration')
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
        validate_model(host, model)
        if host.parallel:
            check(not any(self.services['user']['environment'].get(k)
                          for k in ('TELEGRAM_BOT', 'TELEGRAM_CHAT_ID')), 'Candidate notifications enabled')
            check(self.services['api']['environment']['POSTGRES_HOST'] == 'postgres', 'Foreign database')
        for app in APPS:
            spec = self.services[app]
            check('build' not in spec and spec['image'] == self.env[app.upper() + '_IMAGE'], 'Image override')
        if host.edge:
            check(self.services['postgres']['image'] == 'postgres:15', 'Unexpected database')
            self.ids['postgres'] = image_info('postgres:15')['Id']

    def validate_files(self):
        if self.infra:
            if getattr(self.host, 'parallel', False) or getattr(self.host, 'egress_id', None):
                pin = egress_pin(self.host.base)
                check(pin == getattr(self.host, 'egress_id', None), 'Egress profile changed')
                if pin:
                    check_egress(json.loads(run('docker', 'network', 'inspect', EGRESS))[0],
                                 pin, self.host.project)
            if self.host.test:
                check(not self.isolation.is_symlink() and self.isolation.read_bytes() == self.isolation_bytes,
                      'Isolation checksum')
            check(not any(p.is_symlink() for p in (self.overlay, self.overlay.parent, self.overlay.parent.parent))
                  and self.overlay.is_file() and infra_ref(self.data, self.key, self.overlay) == self.infra,
                  'Infra checksum')
            for name in ('docker-compose.yml', 'docker-compose.verify.yml'):
                path = self.folder / name
                check(not path.is_symlink() and digest(path) == self.data['files'][name], 'Compose checksum')

    def compose(self, *args, **kwargs):
        self.validate_files()
        return run('docker', 'compose', *args, cwd=self.folder, env=self.env, **kwargs)

    def script(self, name, **extra):
        self.validate_files()
        return run('./' + name + '.sh', cwd=self.folder, env={**self.env, **extra})

    def resources(self):
        project = self.host.project
        private = project + '_app-network'
        networks = json.loads(run('docker', 'network', 'inspect', private, self.host.edge))
        if self.host.parallel:
            validate_edge(networks[1], project)
        volumes = json.loads(run('docker', 'volume', 'inspect', project+'_pgdata', project+'_static-data'))
        result = {}
        for net in networks:
            check(net['Driver'] == 'bridge' and (not self.host.test or net['Internal']), 'Network drift')
            if net['Name'] == private:
                labels = net['Labels']
                check(labels['com.docker.compose.project'] == project
                      and labels['com.docker.compose.network'] == 'app-network', 'Foreign network')
            result[net['Name']] = net['Id']
        for vol in volumes:
            labels = vol['Labels']
            check(vol['Driver'] == 'local' and not vol['Options']
                  and labels['com.docker.compose.project'] == project
                  and project + '_' + labels['com.docker.compose.volume'] == vol['Name'], 'Foreign volume')
            result[vol['Name']] = vol['CreatedAt']
        return result

    def inspect(self, *services):
        ids = self.compose('ps','-aq',*services).split()
        check(len(ids) == len(services), 'Missing or duplicate containers')
        items = json.loads(run('docker','inspect',*ids))
        result = {i['Config']['Labels']['com.docker.compose.service']: i for i in items}
        check(set(result) == set(services), 'Unexpected service')
        return result

    def connections(self, app, item, resources, stopped=False):
        project = self.host.project
        edge = self.host.edge
        labels = item['Config']['Labels']
        check(labels.get('com.docker.compose.project') == project
              and labels.get('com.docker.compose.service') == app, 'Foreign container')
        networks = item['NetworkSettings']['Networks']
        private = project + '_app-network'
        expected = {private}
        if edge and app != 'postgres':
            expected = {edge, private} if app == 'api' else {edge}
        if app == 'user' and getattr(self.host, 'egress_id', None):
            expected.add(EGRESS)
            resources = {**resources, EGRESS: self.host.egress_id}
        check(set(networks) == expected, 'Network drift')
        check(not item['HostConfig'].get('PortBindings') and not item['HostConfig'].get('PublishAllPorts')
              and not any((item['NetworkSettings'].get('Ports') or {}).values()), 'Published ports')
        if edge:
            for name, net in networks.items():
                check(net['NetworkID'] == resources[name] or (stopped and not net['NetworkID']), 'Network ID drift')
            if edge in networks:
                aliases = set(networks[edge].get('Aliases') or [])
                check({'monino-' + app, app} <= aliases and aliases <= {
                    'monino-' + app, app, item['Name'].lstrip('/')}, 'Alias drift')
            env = dict(pair.split('=',1) for pair in item['Config']['Env'])
            private_config(env, labels)
            mounts = [(m['Name'], m['Destination']) for m in item['Mounts']
                      if m['Type'] == 'volume' and m['RW']]
            expected_mounts = []
            if app in MOUNTS:
                name, dest = MOUNTS[app]
                expected_mounts.append((project + '_' + name, dest))
            check(len(mounts) == len(item['Mounts']) and mounts == expected_mounts, 'Volume drift')

    def live(self, require_app_health=True, *, replacing=None):
        items = self.inspect('postgres', *APPS)
        resources = self.resources() if self.host.edge else {}
        if self.host.edge:
            members = run('docker', 'ps', '-aq', '--no-trunc', '--filter',
                          'label=com.docker.compose.project=' + self.host.project)
            check(set(members.split()) == {item['Id'] for item in items.values()}, 'Unexpected project container')
        if self.host.edge and self.host.link.is_symlink():
            check(resources == self.host.state()['resources'], 'Resource replacement')
        verify_dependency = False
        for app, item in items.items():
            if replacing is not None:
                check(item['State']['Status'] == 'running', 'Not running ' + app)
            if (app == 'user' and replacing == 'api' and self.host.parallel
                    and item['State']['Health']['Status'] == 'unhealthy'):
                verify_dependency = True
            elif app == 'postgres' or (require_app_health and app != replacing):
                check(item['State']['Health']['Status'] == 'healthy', 'Unhealthy ' + app)
            self.connections(app, item, resources)
            if self.host.edge:
                spec, actual = self.services[app], item['HostConfig']
                check(actual['Memory'] == int(spec['mem_limit'])
                      and actual['NanoCpus'] == round(spec['cpus'] * 1e9)
                      and actual['LogConfig']['Type'] == spec['logging']['driver']
                      and actual['LogConfig']['Config'] == spec['logging']['options'],
                      'Runtime limits or logging drift')
            if app != 'postgres' or self.host.edge:
                check(item['Image'] == self.ids[app], 'Live image mismatch ' + app)
                labels = item['Config']['Labels']
                for k,v in self.services[app].get('labels', {}).items():
                    if k != 'com.moninotools.release':
                        check(labels.get(k) == v, 'Live label mismatch ' + app)
                env = dict(pair.split('=',1) for pair in item['Config']['Env'])
                check(all(env.get(k) == v for k,v in self.services[app]['environment'].items()),
                      'Live configuration mismatch ' + app)
        for app, volume, dest in [('postgres','pgdata','/var/lib/postgresql/data'),('api','static-data','/app/static')]:
            check(any(m.get('Name') == self.host.project + '_' + volume and m['Destination'] == dest
                      for m in items[app]['Mounts']), 'Volume drift')
        if verify_dependency:
            confirm_user_dependency(self, items)
        return {k:v['Id'] for k,v in items.items()}

    def recovery_check(self, candidate, apps, state):
        resources = self.resources()
        check(resources == state['resources'], 'Resource replacement')
        # Compose may have removed the replaced service before interruption.
        ids = self.compose('ps', '-aq', 'postgres', *APPS).split()
        seen = set()
        for item in json.loads(run('docker', 'inspect', *ids)):
            app = item['Config']['Labels']['com.docker.compose.service']
            check(app in self.ids and app not in seen, 'Recovery service drift')
            seen.add(app)
            check(item['Image'] in (self.ids[app], candidate.ids[app]), 'Recovery image drift')
            self.connections(app, item, resources, stopped=app in apps and not item['State']['Running'])
        check(set(self.ids) - seen <= set(apps), 'Missing unchanged service')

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
        if self.host.parallel:
            candidate_smoke()
        elif not self.host.test:
            self.script('smoke-test', **credentials('SMOKE_'))

    def changed(self, other):
        def spec(rel, app):
            service = dict(rel.services[app])
            service['labels'] = {k:v for k,v in service['labels'].items() if k != 'com.moninotools.release'}
            return service
        return [a for a in APPS if spec(self,a) != spec(other,a)]

    def backup(self):
        self.script('create-backup', BACKUP_ROOT=str(self.host.backups))


# This User revision renders / via an uncached GET to api:3000/category.
# Observe a new established connection from the renderer before opening the
# independent API probe. Do not infer causality from a failing proxy response.
DEPENDENCY_PROBE = r"""
const fs = require('fs'), http = require('http'), assert = require('assert');
const api = process.argv[2];
assert.equal(require('net').isIP(api), 4);
const remote = Buffer.from(api.split('.').map(Number)).reverse().toString('hex').toUpperCase() + ':0BB8';
function connections() {
  return new Set(fs.readFileSync('/proc/net/tcp', 'utf8').trim().split('\n').slice(1)
    .map(line => line.trim().split(/\s+/))
    .filter(fields => fields[2] === remote && fields[3] === '01')
    .map(fields => fields[1]));
}
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
const local = 'http://127.0.0.1:3000';
function pending(url, address) {
  const request = http.get(url, {agent:false}, () => process.exit(2));
  request.on('error', () => process.exit(3));
  request.on('socket', socket => socket.on('connect', () => assert.equal(socket.remoteAddress, address)));
  return request;
}
(async () => {
  const before = connections();
  const home = pending(local + '/', '127.0.0.1');
  await sleep(1500);
  const opened = [...connections()].filter(peer => !before.has(peer));
  assert(opened.length > 0);
  const category = pending('http://api:3000/category', api);
  const page = await fetch(local + '/delivery', {redirect:'error', signal:AbortSignal.timeout(3000)});
  assert.equal(page.status, 200);
  assert((await page.text()).includes('Доставка инструмента'));
  await sleep(4000);
  assert(home.socket.bytesWritten && category.socket.bytesWritten);
  assert(!home.socket.connecting && !category.socket.connecting);
  assert(opened.some(peer => connections().has(peer)));
  process.stdout.write('dependency confirmed', () => process.exit(0));
})().catch(() => process.exit(4));
""".encode("utf-8")


def confirm_user_dependency(release, items):
    user = items['user']
    health = user['State']['Health']
    config = user['Config']['Healthcheck']
    logs = health.get('Log', [])[-3:]
    check(release.env['USER_COMMIT'] == '6f99d66dcb3428f91befc5310692c0dc4718285a'
          and release.services['user']['environment']['INTERNAL_API_URL'] == 'http://api:3000/'
          and config['Test'] == release.services['user']['healthcheck']['test']
          and config['Timeout'] == 10_000_000_000 and config['Retries'] == 3
          and health['Status'] == 'unhealthy' and len(logs) == 3
          and all(row['ExitCode'] == -1 and 'timeout' in row['Output'].lower() for row in logs),
          'Unexplained User health failure')
    api = items['api']['NetworkSettings']['Networks'][release.host.edge]['IPAddress']
    try:
        evidence = run('docker', 'exec', '-i', user['Id'], 'node', '-', api,
                       input=DEPENDENCY_PROBE, timeout=15)
    except (sp.CalledProcessError, sp.TimeoutExpired) as error:
        raise ValueError('User dependency not confirmed') from error
    check(evidence == 'dependency confirmed', 'User dependency not confirmed')


def wait_user_health(cid):
    # Docker polls / every 30s. A pending check may first consume its 10s timeout.
    deadline = time.monotonic() + 65
    while True:
        state = json.loads(run('docker', 'inspect', cid))[0]['State']
        check(state['Status'] == 'running', 'User stopped')
        if state['Health']['Status'] == 'healthy':
            return
        check(time.monotonic() < deadline, 'User did not recover')
        time.sleep(2)


def candidate_get(host, path, status=200, body=None):
    # Keep raw bytes: run() strips whitespace, which would accept a trailing LF.
    result = sp.run(['curl', '--disable', '--silent', '--show-error', '--noproxy', '*',
                     '--connect-to', host + ':443:127.0.0.1:18443', '--max-time', '15',
                     '--output', '/dev/null' if body is None else '-', '--write-out', '%{http_code}',
                     'https://' + host + path], check=True, stdout=sp.PIPE, stderr=sp.PIPE,
                    env={'PATH': os.environ['PATH']})
    check(result.stdout == (body or b'') + str(status).encode(), 'Candidate HTTPS mismatch ' + host + path)


def candidate_smoke(replacing=None):
    check(replacing is None or replacing in APPS, 'Unknown rollback service')
    user, admin, api = 'moninotools.ru', 'admin.moninotools.ru', 'api.moninotools.ru'
    for host in (user, admin, api):
        candidate_get(host, '/.well-known/taranich-infra/monino-candidate', body=b'monino-tools-infra/v1')
    if replacing == 'api':
        # The SSR home page depends on API. Check a known public asset directly.
        candidate_get(user, '/google7aa72a5db32a741f.html',
                      body=b'google-site-verification: google7aa72a5db32a741f.html')
    elif replacing != 'user':
        candidate_get(user, '/')
    if replacing != 'admin':
        candidate_get(admin, '/healthz')
    if replacing != 'api':
        candidate_get(api, '/health')
        candidate_get(api, '/tools')
        candidate_get(api, '/auth/profile', 401)


def validate_edge(edge, project, fresh=False):
    check(edge['Name'] == 'edge-monino' and edge['Driver'] == 'bridge', 'Unexpected edge network')
    members = list(edge.get('Containers') or {})
    if not members:
        return
    for item in json.loads(run('docker', 'inspect', *members)):
        labels = item['Config']['Labels'] or {}
        owner = labels.get('com.docker.compose.project')
        check(owner != PROJECT, 'Legacy project on candidate edge')
        if not fresh and owner == project:
            continue
        net = item['NetworkSettings']['Networks']['edge-monino']
        names = set(net.get('Aliases') or []) | set(net.get('DNSNames') or []) | {item['Name'].lstrip('/')}
        check(not names.intersection({*APPS, *('monino-' + app for app in APPS)}), 'Edge alias collision')


def credentials(prefix):
    return {k:v for k,v in os.environ.items() if k.startswith(prefix)}


class Host:
    def __init__(self, base=BASE, project=PROJECT, mode='nginx', *, instance='default'):
        root = instance_root(instance, mode)
        self.parallel = instance == 'parallel'
        if self.parallel:
            check(base == BASE and project == PROJECT, 'Fixed parallel instance')
            base, project = root, PARALLEL
        self.base, self.project = base, project
        self.test = not self.parallel and project != PROJECT
        check(not self.test or re.fullmatch(r'monino-i2-[a-f0-9]{20}', project), 'Test project')
        check(mode in ('nginx','infra'), 'Invalid release mode')
        self.mode = mode
        self.edge = None
        if mode == 'infra':
            self.edge = (project + '-' if self.test else '') + 'edge-monino'
        self.egress_id = egress_pin(base) if self.parallel else None
        self.platform = platform()
        separate = self.test or self.parallel
        self.envfile = base / 'runtime.env' if separate else base.parent / PROJECT / '.env'
        self.backups = base / 'backups' if separate else base.parent / PROJECT / 'backups'
        self.link = base / 'current' if separate else base.parent / 'monino-tools-current'
        self.pending = base / 'pending.json'
        self.resolve = lambda ref: ref

    def saved_tag(self, ref):
        return (self.project if self.test or self.parallel else 'monino-i2') + '-saved:' + ref[7:]

    def lock(self):
        if self.parallel:
            for name in ('lock', 'runtime.env', 'releases', 'backups', 'generations', 'checks',
                         'pending.json', 'pending.tmp', 'prepared.json', 'infra'):
                private_path(self.base, self.base / name)
            check(self.envfile.is_file(), 'Missing runtime.env')
        self.fd = (self.base / 'lock').open('a')
        fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def state(self):
        dest = Path(os.readlink(self.link))
        check(dest.parent.parent == self.base / 'generations' and dest.name == 'current'
              and not dest.parent.is_symlink() and not (dest.parent / 'state.json').is_symlink(), 'Foreign current')
        state = json.loads((dest.parent / 'state.json').read_text())
        check(state.get('mode', 'nginx') == self.mode, 'Release mode mismatch')
        parallel = self.parallel
        check(state.get('instance') == (PARALLEL if parallel else None), 'Release instance mismatch')
        if parallel:
            check(re.fullmatch(HEX, state['current']) and dest.is_symlink()
                  and os.readlink(dest) == str(self.base / 'releases' / state['current']), 'Foreign instance link')
        if self.edge:
            check(dest.parent.name == fingerprint(state), 'Generation checksum')
        check(dest.resolve() == self.base.resolve() / 'releases' / state['current'], 'Pointer drift')
        check(digest(self.envfile) == state['env'], 'Runtime env changed. Review separately.')
        return state

    def commit(self, target, previous, schema):
        state = dict(current=target.key, previous=previous.key if previous else None,
                     schema=schema, env=digest(self.envfile), mode=self.mode)
        if self.parallel:
            state['instance'] = self.project
        if self.edge:
            state.update(current_infra=target.infra, previous_infra=previous.infra if previous else None,
                         resources=target.resources(), generation=secrets.token_hex(12))
        folder = self.base / 'generations' / (fingerprint(state) if self.edge else secrets.token_hex(12))
        folder.mkdir(parents=True)
        (folder / 'state.json').write_text(json.dumps(state))
        (folder / 'current').symlink_to(target.folder)
        temp = self.link.with_name('.next-' + folder.name)
        temp.symlink_to(folder / 'current')
        temp.replace(self.link)

    def switch(self, action, key=None, infra=None):
        check(action in ('deploy', 'rollback', 'recover'), 'Invalid switch')
        space(self.base)
        state = self.state()
        current = Release(self, state['current'], True, state.get('current_infra'))
        previous = Release(self, state['previous'], True, state.get('previous_infra')) if state['previous'] else None
        if action == 'recover':
            journal = json.loads(self.pending.read_text())
            check(journal.get('instance') == (PARALLEL if self.parallel else None), 'Foreign journal')
            origin = (journal['from'], journal.get('from_infra'))
            destination = (journal['to'], journal.get('to_infra'))
            active = (current.key, current.infra)
            check(active in (origin, destination), 'Journal mismatch')
            if self.edge:
                candidate = Release(self, destination[0], infra=destination[1])
                if active == origin:
                    compatible(current, candidate)
                    check(candidate.changed(current) == journal['apps'], 'Journal services')
                    current.recovery_check(candidate, journal['apps'], state)
                else:
                    check(previous and (previous.key, previous.infra) == origin, 'Journal origin')
                    current.live()
            check(current.schema() == state['schema'], FORWARD)
            check(set(journal['apps']) <= set(APPS), 'Invalid recovery services')
            if active == origin:
                for app in journal['apps']:
                    current.start(app)
            current.probe()
            check(current.schema() == state['schema'], FORWARD)
            self.pending.unlink()
            return
        check(not self.pending.exists(), 'Interrupted operation. Inspect and run recover.')
        if action == 'rollback':
            check(previous, 'No previous release')
            target = previous
        else:
            target = Release(self, key, infra=infra)
        compatible(current, target)
        if self.edge:
            check(current.services['postgres'] == target.services['postgres'], 'Database maintenance required')
        apps = target.changed(current)
        replacing = apps[0] if self.parallel and action == 'rollback' and len(apps) == 1 else None
        if self.parallel:
            running = current.live(replacing=replacing)
        else:
            current.live(require_app_health=action != 'rollback')
        check(current.schema() == state['schema'], FORWARD)
        if (current.key, current.infra) == (target.key, target.infra):
            current.probe()
            return
        if self.parallel:
            candidate_smoke(replacing)
        current.backup()
        space(self.base)
        temp = self.pending.with_suffix('.tmp')
        journal = {'from':current.key, 'to':target.key, 'apps':apps,
                   'from_infra':current.infra, 'to_infra':target.infra}
        if self.parallel:
            journal['instance'] = self.project
        temp.write_text(json.dumps(journal))
        temp.replace(self.pending)
        try:
            if action == 'deploy' and 'api' in apps:
                target.migrate()
            check(target.schema() == state['schema'], FORWARD)
            for app in apps:
                target.start(app)
            if replacing == 'api':
                wait_user_health(running['user'])
            target.probe()
            check(target.schema() == state['schema'], FORWARD)
            self.commit(target, current, state['schema'])
        except Exception:
            self.switch('recover')
            raise
        self.pending.unlink()

    def scheduled(self, action):
        state = self.state()
        current = Release(self, state['current'], True, state.get('current_infra'))
        current.live(require_app_health=False)
        if self.parallel:
            check(action == 'backup', 'Remote schedules require separate Infra storage')
            current.backup()
            return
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
    check(record.get('instance') == (PARALLEL if host.parallel else None), 'Foreign verify instance')
    test = Host(folder,record['project'],record.get('mode','nginx'))
    check(test.test, 'Not a test')
    test.resolve = host.resolve
    target = Release(test,record['key'],infra=record.get('infra'))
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
    if test.edge:
        check(run('docker','network','inspect','-f','{{.Id}}',test.edge) == record['edge_id'], 'Foreign edge')
        run('docker','network','rm',record['edge_id'])
    (folder / 'owner.json').rename(folder / 'cleaned.json')


def ensure_unused(test):
    check(test.test, 'Expected disposable project')
    for cmd in [['ps','-a'], ['volume','ls'], ['network','ls']]:
        names = run('docker', *cmd, '--format', '{{.Names}}' if cmd[0] == 'ps' else '{{.Name}}')
        check(test.project not in names and not run('docker', *cmd, '-q', '--filter',
              'label=com.docker.compose.project=' + test.project), 'Test project collision')


def rehearsal(host, key, number, infra=None):
    folder = ticket(host.base,number)
    folder.mkdir(parents=True)
    project = 'monino-i2-' + secrets.token_hex(10)
    test = Host(folder, project, host.mode)
    test.resolve = host.resolve
    test.envfile.write_text('POSTGRES_USER=i2\nPOSTGRES_DB=i2\nPOSTGRES_PASSWORD=' + secrets.token_hex(24)
                            + '\nJWT_SECRET=' + secrets.token_hex(24)
                            + '\nADMIN_EMAIL=verify@example.invalid\nPGADMIN_EMAIL=verify@example.invalid\n'
                            'PGADMIN_PASSWORD=fixture\nTELEGRAM_BOT=\nTELEGRAM_CHAT_ID=\n')
    verify(host.base / 'releases' / key,key)
    shutil.copytree(host.base / 'releases' / key,folder / 'releases' / key)
    if host.edge:
        check(isinstance(infra,str) and re.fullmatch(HEX,infra), 'Expected infra/v1 fingerprint')
        overlay = Path('infra') / infra / 'compose.infra.yaml'
        (folder / overlay).parent.mkdir(parents=True)
        shutil.copyfile(host.base / overlay, folder / overlay)
    target = Release(test,key,infra=infra)
    ensure_unused(test)
    record = dict(run=number,project=project,key=key,status='active',mode=test.mode,infra=infra)
    if host.parallel:
        record['instance'] = PARALLEL
    if test.edge:
        record['edge_id'] = run('docker','network','create','--internal',test.edge)
    owner = folder / 'owner.json'
    owner.write_text(json.dumps(record))
    try:
        schema = initialize(target)
    finally:
        record['status'] = 'finished'
        owner.write_text(json.dumps(record))
        cleanup(host,number)
    (host.base / ('verified-' + (infra or key))).write_text(schema)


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


def preparation(target):
    return dict(instance=target.host.project, key=target.key, infra=target.infra,
                resources=target.resources(), env=digest(target.host.envfile))


def prepare_instance(target):
    """Reserve fresh resources. Restore data separately, without starting the API."""
    host = target.host
    marker = host.base / 'prepared.json'
    check(host.parallel and not os.path.lexists(marker), 'Already prepared')
    for cmd in (('ps', '-a'), ('network', 'ls'), ('volume', 'ls')):
        names = run('docker', *cmd, '--format', '{{.Names}}' if cmd[0] == 'ps' else '{{.Name}}')
        check(host.project not in names and not run('docker', *cmd, '-q', '--filter',
              'label=com.docker.compose.project=' + host.project), 'Occupied candidate resources')
    validate_edge(json.loads(run('docker', 'network', 'inspect', host.edge))[0], host.project, fresh=True)
    target.compose('create', '--no-build', '--pull', 'never', 'postgres', 'api')
    target.compose('up', '-d', '--no-deps', '--no-build', '--pull', 'never', '--wait', 'postgres')
    check_restore_stage(target)
    with marker.open('x') as output:
        json.dump(preparation(target), output)


def check_restore_stage(target):
    items = target.inspect('postgres', 'api')
    ids = run('docker', 'ps', '-aq', '--no-trunc', '--filter',
              'label=com.docker.compose.project=' + target.host.project)
    check(set(ids.split()) == {i['Id'] for i in items.values()}, 'Unexpected restore containers')
    check(items['api']['State']['Status'] == 'created'
          and items['postgres']['State']['Health']['Status'] == 'healthy', 'Unexpected restore stage')
    for app, item in items.items():
        check(item['Image'] == target.ids[app]
              and item['Config']['Labels']['com.docker.compose.project'] == target.host.project,
              'Foreign restore container')
        name, dest = MOUNTS[app]
        check(len(item['Mounts']) == 1 and item['Mounts'][0].get('Name') == target.host.project + '_' + name
              and item['Mounts'][0]['Destination'] == dest, 'Foreign restore volume')
    target.connections('postgres', items['postgres'], target.resources())


def check_prepared(target):
    marker = target.host.base / 'prepared.json'
    check(json.loads(marker.read_text()) == preparation(target), 'Prepared instance drift')


def main(action):
    os.umask(0o077)
    host = Host(mode=os.getenv('RELEASE_MODE','nginx'), instance=os.getenv('RELEASE_INSTANCE','default'))
    infra = os.getenv('INFRA_REF')
    selected = ('verify', 'deploy', 'register')
    if host.parallel:
        selected += ('prepare', 'start-restored')
    check(infra is None or (host.edge and action in selected), 'Unexpected INFRA_REF')
    if action in selected and host.edge:
        check(infra and re.fullmatch(HEX, infra), 'Expected infra/v1 fingerprint')
    if action == 'adopt':
        check(not host.edge, 'Import legacy installation in nginx mode')
    host.lock()
    key = os.getenv('RELEASE_REF','')
    if host.parallel:
        check(run('docker', 'compose', 'version', '--short').lstrip('v') == '5.4.0', 'Compose version')
        check(action == 'recover' or not os.path.lexists(host.pending), 'Pending operation')
        if infra:
            private_path(host.base, host.base / 'infra' / infra / 'compose.infra.yaml')
            private_path(host.base, host.base / ('verified-' + infra))
    if action in selected or action == 'adopt':
        space(host.base)
        check(re.fullmatch(HEX,key), 'Use a trusted manifest checksum')
        data = verify(host.base / 'releases' / key,key)
        check(data['platform'] == host.platform, 'Platform mismatch')
        if host.edge:
            overlay = host.base / 'infra' / infra / 'compose.infra.yaml'
            check(infra_ref(data, key, overlay) == infra, 'Infra checksum')
        if action == 'verify':
            for image in data['images'].values():
                run('docker','pull','--platform',host.platform,image)
            space(host.base)
            rehearsal(host,key,os.environ['RUN_ID'],infra)
            return
        schema = (host.base / ('verified-' + (infra or key))).read_text()
        check(re.fullmatch(HEX, schema), 'Invalid verification marker')
        if action in ('prepare', 'start-restored', 'register') and host.parallel:
            check(not os.path.lexists(host.link), 'Expected unmanaged Infra installation')
            target = Release(host, key, infra=infra)
            if action == 'prepare':
                prepare_instance(target)
                return
            check_prepared(target)
            if action == 'start-restored':
                check_restore_stage(target)
                actual = target.schema()
                check_verified_schema(host, key, infra, schema, actual)
                for app in APPS:
                    target.start(app)
                target.live()
                check(target.schema() == actual, FORWARD)
                return
        if action == 'register':
            check(host.edge and not os.path.lexists(host.link) and not host.pending.exists(),
                  'Expected unmanaged Infra installation')
            if not host.parallel:
                target = Release(host, key, infra=infra)
            target.probe()
            actual = target.schema()
            check_verified_schema(host, key, infra, schema, actual)
            target.backup()
            check(target.schema() == actual, FORWARD)
            host.commit(target, None, actual)
            return
        if action == 'adopt':
            adopt(host,key,schema)
            return
        check_verified_schema(host, key, infra, schema, host.state()['schema'])
    if action in ('deploy','rollback','recover'):
        space(host.base)
        host.switch(action,key,infra)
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
