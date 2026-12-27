"""Only in the nested Infra host. All data, DNS and registry endpoints are synthetic."""
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess as sp
import sys
import time

from prepare import isolated, check, docker, run
isolated()
from parallel import Stack, OLD, NEW, LINK, wait_ready
from listeners import old_listener, new_listener, probe
from restore_copy import inventory
from controller_state import inspect_state
from bundle import APPS, REGISTRY, digest, seal, sha, verify
from release import Host, Release, initialize, infra_ref

ROOT = '3f35e1cb5205c8346222e65c677731c8587ecba4'
MIGRATIONS = {p.name:digest(p) for p in Path('migrations').iterdir()}
ENV = dict(os.environ, RELEASE_MODE='infra', RELEASE_INSTANCE='parallel')


def cli(action, rel=None, *, fail=None, number=None):
    env = ENV.copy()
    if rel:
        env.update(RELEASE_REF=rel.key, INFRA_REF=rel.infra)
    if number:
        env['RUN_ID'] = str(number)
    cmd = ['/lab/controller/'+action+'.sh'] if action in ('deploy','rollback') else [
        sys.executable, '-B', '/lab/controller/release.py', action]
    result = sp.run(cmd, env=env, capture_output=True, timeout=600)
    if fail and result.returncode and fail.encode() in result.stderr:
        print(action, 'refused: '+fail)
        return
    if result.returncode or fail:
        # Diagnostics limited to controller source locations and known errors.
        for line in result.stderr.decode(errors='replace').splitlines():
            if line.startswith(('  File "/lab/controller/', 'ValueError:', 'Operation failed')):
                print(line[:120])
        raise RuntimeError('failed: '+action)
    print(action, 'OK')


def image(app, source, version=None):
    cid = docker('create','--network','none','--pull','never',source)
    name = 'yaroslavtaranich/monino-tools-'+app
    tag = 'localhost:443/'+name+':'+secrets.token_hex(4)
    args = ['-c','LABEL rehearsal.variant='+secrets.token_hex(6)]
    if version:
        rev = version['USER_COMMIT']
        for src,dest in [('.next/standalone/.next/.','.next'),('.next/static/.','.next/static'),
                         ('.next/standalone/server.js',''),('public/.','public')]:
            docker('cp','user/'+src,cid+':/app/'+dest)
        inputs = sha(('\n'.join([rev,'2.2.0','NEXT_PUBLIC_API_URL=https://api.moninotools.ru/',
                                 'linux/arm64',''])).encode())
        args += ['-c', 'LABEL org.opencontainers.image.version=2.2.0 org.opencontainers.image.revision='
                 +rev+' com.moninotools.inputs='+inputs]
    docker('commit',*args,cid,tag)
    docker('rm','-v',cid)
    docker('push',tag)
    result = docker('image','inspect',tag,'--format','{{index .RepoDigests 0}}')
    ref = REGISTRY + app + '@'+result.split('@')[1]
    docker('pull',ref)
    return ref


def release(host, refs, legacy=False):
    folder = Path('stage')
    shutil.copytree('template',folder)
    if not legacy:
        shutil.copyfile('accepted.env',folder/'release.env')
    key = seal(folder,ROOT,'linux/arm64',refs,MIGRATIONS)
    dest = host.base/'releases'/key
    dest.parent.mkdir(parents=True,exist_ok=True)
    folder.rename(dest)
    if legacy:
        return Release(host,key)
    overlay = Path('compose.infra.yaml')
    ref = infra_ref(verify(dest,key),key,overlay)
    path = host.base/'infra'/ref
    path.mkdir(parents=True)
    shutil.copyfile(overlay,path/overlay.name)
    return Release(host,key,infra=ref)


def runtime(host):
    host.base.mkdir()
    host.envfile.write_text('POSTGRES_USER=i2\nPOSTGRES_DB=i2\nPOSTGRES_PASSWORD='+secrets.token_hex(20)
        +'\nJWT_SECRET='+secrets.token_hex(30)+'\nADMIN_EMAIL=test@example.invalid\n'
        'PGADMIN_EMAIL=test@example.invalid\nPGADMIN_PASSWORD=fixture\nTELEGRAM_BOT=\nTELEGRAM_CHAT_ID=\n')


def candidate_state(rel):
    rel.live()
    return {a:(v['Id'],v['Image'],v['State']['StartedAt'],v['RestartCount'])
            for a,v in rel.inspect('postgres',*APPS).items()}


def unchanged(old, before):
    check(old.state()==before, 'legacy drift')
    probe('old')


def wait_candidate():
    run('curl','--retry','6','--retry-all-errors','--retry-delay','1','--noproxy','*','--connect-to',
        'api.moninotools.ru:443:127.0.0.1:18443','--max-time','10','-fsS','https://api.moninotools.ru/health')


def caddy_config(config):
    Path('override.conf').write_text(config)
    docker('stop','new')
    docker('cp','override.conf','new:/etc/caddy/Caddyfile')
    docker('start','new')
    wait_candidate()


def rollback_guards(rel, sql):
    host = rel.host
    original = host.state()
    ids = rel.live()
    config = Path('new.conf').read_text()
    count = len(list(host.backups.iterdir()))

    def blocked(reason):
        cli('rollback',fail=reason)
        check(host.state()==original and not host.pending.exists(), 'state changed during refusal')
        check(ids == {k:v['Id'] for k,v in rel.inspect('postgres',*APPS).items()}, 'unexpected swap')

    docker('stop','new')
    blocked('Operation failed')
    caddy_config(config.replace('monino-tools-infra/v1','wrong',1))
    blocked('Candidate HTTPS mismatch moninotools.ru/.well-known')
    caddy_config(config.replace('admin.moninotools.ru {','admin.moninotools.ru {\n respond /healthz 503'))
    blocked('Candidate HTTPS mismatch admin.moninotools.ru/healthz')
    caddy_config(config)
    sql('CREATE TABLE drift(id int)')
    blocked('Incompatible database')
    sql('DROP TABLE drift')
    docker('network','connect','candidate-entry',ids['admin'])
    blocked('Network drift')
    docker('network','disconnect','candidate-entry',ids['admin'])
    saved = host.base/'saved-backups'
    host.backups.rename(saved)
    host.backups.touch()
    blocked('Operation failed')
    host.backups.unlink()
    saved.rename(host.backups)
    check(len(list(host.backups.iterdir()))==count, 'unexpected backup')
    rel.probe()


def failed_commit(rel):
    host = rel.host
    original = host.state()
    ids = rel.live()
    config = Path('new.conf').read_text()
    caddy_config(config.replace('admin.moninotools.ru {','admin.moninotools.ru {\n respond /healthz 503'))
    cli('rollback',fail='Candidate HTTPS mismatch admin.moninotools.ru/healthz')
    check(host.state()==original and host.pending.exists(), 'unsafe commit after failed probe')
    check(rel.live()['admin']!=ids['admin'], 'no replacement')
    caddy_config(config)
    cli('recover')
    check(host.state()==original and not host.pending.exists(), 'failed recovery')
    rel.probe()


def break_app(app, cid):
    host, path = {'user':('moninotools.ru','/'), 'api':('api.moninotools.ru','/health'),
                  'admin':('admin.moninotools.ru','/healthz')}[app]
    if app == 'admin':
        Path('fault.conf').write_text('server { listen 80; location / { return 503; } }')
        docker('cp','fault.conf',cid+':/etc/nginx/conf.d/default.conf')
        docker('exec',cid,'nginx','-s','reload')
        time.sleep(1)
    else:
        # Suspend Node only. Docker can still inspect and replace the running container.
        docker('kill','--signal=STOP',cid)
    result = sp.run(['curl','--disable','--noproxy','*','--connect-to',host+':443:127.0.0.1:18443',
                     '--max-time','4','-s','-o','/dev/null','-w','%{http_code}','https://'+host+path],
                    capture_output=True)
    check((result.returncode,result.stdout) in [(28,b'000'),(0,b'502'),(0,b'503')], 'fault not reproduced')
    print('upstream failure confirmed',app,result.returncode,result.stdout)


def wait_health(cid, expected):
    deadline = time.monotonic() + 155
    while time.monotonic() < deadline:
        state = json.loads(docker('inspect', '-f', '{{json .State}}', cid))
        check(state['Status'] == 'running', 'container no longer running')
        if state['Health']['Status'] == expected:
            if expected == 'unhealthy':
                print('Timeout evidence', [(r['ExitCode'], 'timeout' in r['Output'].lower())
                                           for r in state['Health']['Log'][-3:]])
            print('User', expected, 'failing streak', state['Health']['FailingStreak'])
            return
        time.sleep(2)
    raise RuntimeError('User health timeout: ' + expected)


def sustained_failure(baseline, variant, check_state):
    host = variant.host
    cli('deploy', variant)
    initial = candidate_state(variant)
    user, api = initial['user'][0], initial['api'][0]
    state = host.state()
    backups = set(host.backups.iterdir())

    def refused():
        cli('rollback', fail='User dependency not confirmed')
        check(host.state() == state and not host.pending.exists(), 'refusal changed generation')
        check(set(host.backups.iterdir()) == backups, 'backup before dependency confirmation')
        check(variant.live(require_app_health=False) == {k:v[0] for k,v in initial.items()},
              'refusal changed containers')
        check_state()

    # Real, independent User outage with a healthy API. Identical timeout history.
    break_app('user', user)
    wait_health(user, 'unhealthy')
    check(docker('inspect', '-f', '{{.State.Health.Status}}', api) == 'healthy', 'expected healthy API')
    refused()
    docker('kill', '--signal=CONT', user)
    wait_health(user, 'healthy')
    variant.probe()

    break_app('api', api)
    wait_health(user, 'unhealthy')
    print('API health during dependency failure', docker('inspect', '-f', '{{.State.Health.Status}}', api))
    # When both processes hang, the renderer cannot make a new API request.
    docker('kill', '--signal=STOP', user)
    refused()
    docker('kill', '--signal=CONT', user)
    time.sleep(2)
    check(docker('inspect', '-f', '{{.State.Health.Status}}', user) == 'unhealthy', 'expected dependent failure')
    cli('rollback')
    now = candidate_state(baseline)
    check({k for k in now if now[k] != initial[k]} == {'api'} and now['api'][1] != initial['api'][1],
          'unexpected replacement after long failure')
    result = host.state()
    check((result['current'], result['previous']) == (baseline.key, variant.key), 'generation drift')
    new_backup, = set(host.backups.iterdir()) - backups
    run('./verify-backup.sh', str(new_backup), cwd=baseline.folder, env=baseline.env)
    baseline.probe()
    check_state()
    print('Sustained API outage rollback and independent User failure checks OK')


def exercise(host, baseline, variants, old, before, backup):
    def check_state():
        inspect_state(host.base, 'infra', instance='parallel')
        check(not os.path.lexists(host.pending), 'pending left behind')
        check(inventory(baseline)==before[1] and baseline.schema()==before[3], 'data drift')
        unchanged(old,before)

    occupied = NEW+'_pgdata'
    docker('volume','create','--label','owner=fixture',occupied)
    cli('prepare',baseline,fail='Occupied candidate resources')
    check(docker('volume','inspect',occupied,'-f','{{.Labels.owner}}')=='fixture','foreign volume changed')
    docker('volume','rm',occupied)
    foreign = docker('create','--network','edge-monino','--network-alias','monino-user',
                     '--pull','never','nginx:alpine')
    docker('start',foreign)
    cli('prepare',baseline,fail='Edge alias collision')
    docker('rm','-fv',foreign)
    cli('prepare',baseline)
    cli('prepare',baseline,fail='Already prepared')
    unchanged(old,before)
    check(baseline.compose('ps','--services','--status','running')=='postgres','early application start')
    check(baseline.compose('exec','-T','postgres','psql','-XAt','-U','i2','-d','i2','-c',
          "SELECT count(*) FROM pg_tables WHERE schemaname='public'")=='0','not empty')
    baseline.compose('exec','-T','postgres','pg_restore','-U','i2','-d','i2','--no-owner','--no-acl',
                     '--single-transaction','--exit-on-error',input=(backup/'postgres.dump').read_bytes())
    baseline.compose('run','--rm','--no-deps','--pull','never','-T','api','sh','-ec',
                     'test -z "$(ls -A /app/static)" && tar -C /app/static -xzf -',
                     input=(backup/'static-data.tar.gz').read_bytes())
    def sql(command):
        baseline.compose('exec','-T','postgres','psql','-XAt','-U','i2','-d','i2','-c',command)
    sql('CREATE TABLE drift(id int)')
    cli('start-restored',baseline,fail='Incompatible database')
    sql('DROP TABLE drift')
    cli('start-restored',baseline)
    inspect_state(host.base,'infra',instance='parallel',register=True,key=baseline.key,ref=baseline.infra)
    cli('register',baseline,fail='Operation failed')
    check(not os.path.lexists(host.link) and not host.backups.exists(),'failed register mutation')
    unchanged(old,before)
    new_listener(read_only=True)
    wait_candidate()
    cli('register',baseline)
    check_state()
    original = host.state()
    check(original['previous'] is None and original['previous_infra'] is None,'unexpected previous')
    cli('register',baseline,fail='Expected unmanaged')
    cli('rollback',fail='No previous release')
    archive, = host.backups.iterdir()
    run('./verify-backup.sh',str(archive),cwd=baseline.folder,env=baseline.env)
    cli('backup')
    docker('stop','new')
    cli('deploy',variants['user'],fail='Operation failed')
    check(host.state()==original,'unexpected switch')
    check_state()
    docker('start','new')
    wait_candidate()
    for app, variant in variants.items():
        initial = candidate_state(baseline)
        for action, target, previous in [('deploy',variant,baseline), ('rollback',baseline,variant)]:
            if action == 'rollback':
                if app == 'user':
                    rollback_guards(variant, sql)
                if app == 'admin':
                    failed_commit(variant)
                    initial = candidate_state(variant)
                check_state()
                break_app(app, initial[app][0])
            count = len(list(host.backups.iterdir()))
            cli(action,variant if action=='deploy' else None)
            now = candidate_state(target)
            check({name for name in now if now[name]!=initial[name]}=={app}
                  and now[app][1]!=initial[app][1], 'unexpected replacement')
            state = host.state()
            check((state['current'],state['previous'])==(target.key,previous.key)
                  and len(list(host.backups.iterdir()))==count+1, 'generation or backup drift')
            check_state()
            initial = now
        print('selective round trip',app)
    target = variants['admin']
    baseline.backup()
    host.pending.write_text(json.dumps({'from':baseline.key,'to':target.key,'from_infra':baseline.infra,
                                        'to_infra':target.infra,'apps':['admin'],'instance':NEW}))
    target.start('admin')
    cli('rollback',fail='Pending operation')
    cli('recover')
    baseline.live()
    check_state()
    sustained_failure(baseline, variants['api'], check_state)
    print('Recovery, data, old current, container identity and TLS OK')


def main():
    isolated()
    os.umask(0o077)
    host = Host(mode='infra',instance='parallel')
    check(host.project==NEW and not host.test and not host.base.exists(), 'unsafe instance')
    source = Host(Path('/lab/origin'),'monino-i2-'+'a'*20)
    runtime(source)
    runtime(host)
    refs = json.loads(Path('refs.json').read_text())
    seed = release(source, refs, legacy=True)
    initialize(seed)
    seed.backup()
    backup, = source.backups.iterdir()
    seed.compose('stop')
    old = Stack(seed,OLD)
    old.restore(backup)
    legacy = Path('/root/monino-tools-releases/fixture/release')
    legacy.mkdir(parents=True)
    LINK.symlink_to(legacy)
    old_listener(old)
    wait_ready('old')
    before = old.state()
    registry = sp.Popen(['docker-registry','serve','registry.yml'],stdout=sp.DEVNULL,stderr=sp.DEVNULL)
    try:
        time.sleep(1)
        versions = dict(line.split('=',1) for line in Path('accepted.env').read_text().splitlines())
        refs['user'] = image('user',refs['user'],versions)
        baseline = release(host,refs)
        cli('verify',baseline,number=1)
        variants = {}
        for i,app in enumerate(('user','api','admin'),2):
            variants[app] = release(host,{**refs,app:image(app,refs[app])})
            cli('verify',variants[app],number=i)
        unchanged(old,before)
    finally:
        registry.terminate()
        registry.wait(timeout=10)
    docker('network','create','--internal','edge-monino')
    docker('network','create','candidate-entry')
    exercise(host,baseline,variants,old,before,backup)


if __name__ == '__main__':
    main()
