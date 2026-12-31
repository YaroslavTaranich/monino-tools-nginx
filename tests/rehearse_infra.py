"""Run via tests/rehearse.py PREFIX --infra. Docker Desktop, offline only."""
from contextlib import contextmanager
import json
from pathlib import Path
import shutil
import subprocess as sp
import sys
import time

from bundle import APPS, digest, sha
from release import Host, Release, fingerprint, initialize, run, rehearsal

ROOT = Path(__file__).resolve().parents[2] / 'taranich-infra'
sys.path.insert(0, str(ROOT / 'scripts'))
from release_manifest import describe, MONINO


def docker(*args):
    return run('docker', *args)


def selection(host, key, variant=False):
    manifest = describe(MONINO, host.base / 'releases' / key)
    body = (ROOT / 'projects' / MONINO / 'compose.infra.yaml').read_bytes()
    if variant:
        body = body.replace(b'320m', b'324m')
        manifest['override_sha256'] = sha(body)
    ref = fingerprint(manifest)
    path = host.base / 'infra' / ref / 'compose.infra.yaml'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)
    return ref


@contextmanager
def caddy(host):
    config = '''{
    admin off
    auto_https disable_redirects
}
https://monino.test {
    tls internal
    handle_path /backend/* {
        reverse_proxy monino-api:3000
    }
    handle_path /panel/* {
        reverse_proxy monino-admin:80
    }
    handle {
        reverse_proxy monino-user:3000
    }
}'''
    cid = docker('create', '--pull', 'never', '--network', host.edge, '--network-alias', 'monino.test',
                 '--name', host.project+'-caddy', '--tmpfs', '/data', '--tmpfs', '/config',
                 'caddy:2-alpine', 'sh', '-ec', 'echo "$1" | caddy run --config - --adapter caddyfile',
                 'sh', config)
    try:
        for _ in range(3):
            try:
                run('docker','start',cid,timeout=5)
                break
            except sp.TimeoutExpired:
                if docker('inspect','-f','{{.State.Running}}',cid) == 'true':
                    break
        for _ in range(30):
            try:
                cert = docker('exec',cid,'cat','/data/caddy/pki/authorities/local/root.crt')
                break
            except sp.CalledProcessError:
                time.sleep(.3)
        else:
            raise AssertionError('No Caddy CA')
        yield cid, cert
    finally:
        docker('rm','-fv',cid)


def https(rel, cert, cookie):
    script = r"""
const https = require('https');
const request = (path, body) => new Promise((resolve,reject)=>{
  const req = https.request('https://monino.test'+path, {
    ca, method:body?'POST':'GET', timeout:8000,
    headers:{cookie,'Content-Type':'application/json'}
  }, res=>{
    let data='';
    res.on('data',chunk=>data+=chunk);
    res.on('end',()=>{
      if(res.statusCode!==200 || !data.length) return reject(Error(path+' '+res.statusCode));
      if(path.includes('/login')) cookie=res.headers['set-cookie'][0].split(';')[0];
      if(path.includes('/drills/') && !data.includes('image/gallery.png')) return reject(Error('gallery'));
      resolve();
    });
  });
  req.on('error',reject).on('timeout',()=>req.destroy()).end(body);
});
(async()=>{
  if(!cookie) await request('/backend/auth/login',JSON.stringify({name:'fixture',password:'local-fixture'}));
  for(const path of ['/backend/auth/profile','/backend/health','/backend/tools','/panel/healthz','/','/drills/drill'])
    await request(path);
  process.stdout.write(cookie);
})().catch(e=>{console.error(e.message);process.exit(1)});
"""
    source = 'let [ca,cookie]=' + json.dumps([cert,cookie]) + ';\n' + script
    result = rel.compose('exec','-T','api','node','-',input=source.encode())
    assert result and (not cookie or cookie == result)
    return result


def sql(rel, query):
    return rel.compose('exec','-T','postgres','psql','-XAtq','-v','ON_ERROR_STOP=1','-U','i2','-d','i2','-c',query)


def data(rel):
    rows = sql(rel, ' UNION ALL '.join(
        f'(SELECT row_to_json(t)::text FROM {name} t ORDER BY 1)'
        for name in ('categories','tools','tool_images','"SequelizeMeta"')))
    return sha((rows + rel.compose('exec','-T','api','sha256sum',
                 '/app/static/image/test.png','/app/static/image/gallery.png')).encode())


def snapshot(rel, cid):
    ids = rel.live()
    items = json.loads(docker('inspect', *ids.values(), cid))
    return {name:(i['Id'],i['State']['StartedAt'],i['RestartCount'],i['Image'])
            for name,i in zip([*ids,'caddy'],items)}


def refused(action, why):
    try:
        action()
    except (ValueError, BlockingIOError) as error:
        assert why in str(error), str(error)
        print('Refused', why)
        return
    raise AssertionError('Expected refusal: '+why)


def exercise(host, key, make, refs):
    if '--user-egress' not in sys.argv:
        return exercise_infra(host, key, make, refs)
    from release import EGRESS, egress_pin
    assert host.test and host.edge and '--verify' not in sys.argv
    assert docker('context', 'show') == 'desktop-linux'
    assert EGRESS not in docker('network', 'ls', '--format', '{{.Name}}').splitlines()
    profile = 'compose.user-egress.yaml'
    shutil.copyfile(ROOT / 'projects' / MONINO / profile, host.base / profile)
    nid = docker('network', 'create', '--label', 'taranich.purpose='+EGRESS,
                 '--label', 'test.owner='+host.project, EGRESS)
    try:
        (host.base / 'user-egress.id').write_text(nid)
        host.egress_id = egress_pin(host.base)
        exercise_infra(host, key, make, refs)
    finally:
        net, = json.loads(docker('network', 'inspect', nid))
        assert net['Labels']['test.owner'] == host.project and not net['Containers']
        docker('network', 'rm', nid)


def exercise_infra(host, key, make, refs):
    ref = selection(host,key)
    first = Release(host,key,infra=ref)
    if '--verify' in sys.argv:
        rehearsal(host,key,'103',ref)
        assert (host.base/('verified-'+ref)).is_file()
        print('Infra verify OK')
        return
    edge_id = docker('network','create','--internal',host.edge)
    try:
        initialize(first)
        print('Infra initialization OK')
        with caddy(host) as (cid,cert):
            switches(host, first, make, refs, cid, cert)
    finally:
        first.compose('down','--volumes')
        docker('network','rm',edge_id)
        from release import ensure_unused
        ensure_unused(host)
        print('Infra cleanup OK')


def switches(host, first, make, refs, cid, cert):
    cookie = https(first,cert,'')
    initial = snapshot(first,cid)
    saved = data(first)
    refused(lambda:Host(host.base,host.project,'infra').lock(),'temporarily unavailable')
    refused(lambda:Host(host.base,host.project).state(),'mode mismatch')
    user_only = '--user-egress' in sys.argv
    for app in (('user',) if user_only else ('user','api','admin')):
        key = make([app])
        ref = selection(host,key,app=='user')
        target = Release(host,key,infra=ref)
        before = snapshot(first,cid)
        for action, rel, old in [('deploy',target,first), ('rollback',first,target)]:
            backups = set(host.backups.iterdir()) if host.backups.exists() else set()
            if action == 'deploy':
                host.switch(action,key,ref)
            else:
                host.switch(action)
            after = snapshot(rel,cid)
            assert {k for k in before if before[k]!=after[k]} == {app}
            assert after[app][0]!=before[app][0] and after[app][3]!=before[app][3]
            assert data(rel)==saved and https(rel,cert,cookie)==cookie
            state = host.state()
            assert (state['current'],state['current_infra']) == (rel.key,rel.infra)
            assert (state['previous'],state['previous_infra']) == (old.key,old.infra)
            assert not host.pending.exists()
            backup, = set(host.backups.iterdir()) - backups
            assert digest(backup/'release.json') == old.key
            if app=='user':
                assert rel.inspect('user')['user']['HostConfig']['Memory'] == (324 if action=='deploy' else 320)*1024**2
            if user_only:
                from release import EGRESS
                user = rel.inspect('user')['user']
                assert user['NetworkSettings']['Networks'][EGRESS]['NetworkID'] == host.egress_id
                assert set(json.loads(docker('network','inspect',EGRESS))[0]['Containers']) == {user['Id']}
                routes = docker('exec',user['Id'],'cat','/proc/net/route')
                assert any(line.split()[1] == '00000000' for line in routes.splitlines()[1:])
            print(action,app,'OK')
            before = after
        assert after[app][3] == initial[app][3]
    if user_only:
        print('Host.switch User A/B/A, pinned egress, HTTPS, session, data, backups OK')
        return
    negatives(host,first,target,make,refs,cid,cert,cookie,saved)


def restore(first, backup, saved):
    import secrets
    from release import ensure_unused
    base = first.host.base / 'restore'
    base.mkdir()
    test = Host(base,'monino-i2-'+secrets.token_hex(10))
    ensure_unused(test)
    test.resolve = first.host.resolve
    shutil.copyfile(first.host.envfile,test.envfile)
    shutil.copytree(first.folder,base/'releases'/first.key)
    rel = Release(test,first.key)
    try:
        rel.start('postgres')
        run('./restore-backup.sh',str(backup),cwd=rel.folder,
            env=dict(rel.env, RESTORE_CONFIRM='yes', RESTORE_START_SERVICES='no'))
        for app in APPS:
            rel.start(app)
        rel.probe()
        assert data(rel) == saved and rel.schema() == first.host.state()['schema']
        print('Standalone restore from Infra backup OK')
    finally:
        rel.compose('down','--volumes')
        ensure_unused(test)


def negatives(host, first, target, make, refs, cid, cert, cookie, saved):
    snapshot_a = snapshot(first,cid)
    backups = set(host.backups.iterdir())
    restore(first,sorted(backups)[0],saved)
    rollback = lambda:host.switch('rollback')
    ids = first.live()
    docker('network','connect',host.edge,ids['postgres'])
    try:
        refused(rollback,'Network drift')
    finally:
        docker('network','disconnect',host.edge,ids['postgres'])
    docker('network','disconnect',host.edge,ids['admin'])
    refused(rollback,'Network drift')
    docker('network','connect','--alias','wrong',host.edge,ids['admin'])
    refused(rollback,'Alias drift')
    docker('network','disconnect',host.edge,ids['admin'])
    docker('network','connect','--alias','admin','--alias','monino-admin',host.edge,ids['admin'])
    for path, why in [(first.overlay,'Infra checksum'),(target.overlay,'Infra checksum'),
                      (target.folder/'release.json','Manifest checksum')]:
        original = path.read_bytes()
        try:
            path.write_bytes(original+b' ')
            refused(rollback,why)
        finally:
            path.write_bytes(original)
    sql(first,'CREATE TABLE drift(id int)')
    refused(rollback,'Incompatible')
    sql(first,'DROP TABLE drift')
    sql(first,"""INSERT INTO "SequelizeMeta" VALUES ('010-unknown')""")
    refused(rollback,'Incompatible')
    sql(first,"""DELETE FROM "SequelizeMeta" WHERE name='010-unknown'""")
    incompatible = make(extra=True)
    refused(lambda:host.switch('deploy',incompatible,selection(host,incompatible)),'Incompatible')
    # A valid-looking but different image digest must invalidate the trusted selection.
    manifest = describe(MONINO, target.folder)
    manifest['images']['api'] = manifest['images']['api'][:-64] + 'f'*64
    foreign = fingerprint(manifest)
    shutil.copytree(target.overlay.parent, host.base / 'infra' / foreign)
    refused(lambda:host.switch('deploy',target.key,foreign),'Infra checksum')
    image = first.data['images']['api']
    old = refs[image]
    try:
        refs[image] = old[:-1]+'b'
        refused(rollback,'Live image mismatch')
    finally:
        refs[image] = old
    assert snapshot(first,cid)==snapshot_a and backups==set(host.backups.iterdir())
    assert not host.pending.exists() and data(first)==saved
    assert https(first,cert,cookie)==cookie
    broken = make(['admin'],broken=True)
    try:
        host.switch('deploy',broken,selection(host,broken))
    except sp.CalledProcessError as error:
        assert 'up' in error.cmd and 'admin' in error.cmd
        assert len(set(host.backups.iterdir()) - backups)==1
    else:
        raise AssertionError('Expected unhealthy start')
    assert host.state()['current']==first.key and not host.pending.exists()
    assert snapshot(first,cid)['admin'][3]==snapshot_a['admin'][3]
    print('Automatic recovery OK')
    first.backup()
    host.pending.write_text(json.dumps({'from':first.key,'from_infra':first.infra,'to':target.key,
                                        'to_infra':target.infra,'apps':['admin']}))
    target.start('admin')
    refused(rollback,'Interrupted')
    host.switch('recover')
    assert not host.pending.exists() and data(first)==saved and https(first,cert,cookie)==cookie
    final = snapshot(first,cid)
    assert final['admin'][3]==snapshot_a['admin'][3]
    assert all(final[k]==v for k,v in snapshot_a.items() if k!='admin')
    print('Interrupted switch recovery, persistent session and data OK')
