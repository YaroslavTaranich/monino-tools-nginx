"""Prepare the pinned Infra nested lab without writing to its checkout."""
import hashlib
from pathlib import Path
import shutil
import subprocess as sp
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from bundle import FILES
from controller_package import build

INFRA = ROOT.parent / 'taranich-infra'
LAB = INFRA / 'tests/register_lab'
BASE = '3f35e1cb5205c8346222e65c677731c8587ecba4'
PINS = {
    'run.sh': '3f0a7437217f57fae3c9746198dafa2c2fc2a6c4cc7bcc9ab20b1e5acd67d8b3',
    'prepare.py': '2c0fb2995f0f0452f757685d38bb53c0f7e471a1ab1a8611bd03995046cf3749',
    'setup.py': 'f36e3545f11a6e9156188ccb5cac48c5294fa0f078a63bf9219c3cd27f8f3724',
    'listeners.py': '5fe3de50856158d3ccff98ba7f46c394d86113dc8a06308f756061656c1983fd',
    'parallel.py': '939f52a9a4cb419a8ea5d9f43d8b0583d6b6d20ee8acd23cf0a01fe8124152f4',
    'return_edge.py': 'f0206033f07e07323baee8da5bdc0fef02c4496288a07cc0a13008b274c85b5f',
    'restore_copy.py': 'f7ba83bb5831c7151b9ab1c6fb2381039f69d1b72d5e0d1c3bb56b1b8cf74d4d',
}


def export(work, user):
    lab = work / 'tests/register_lab'
    lab.mkdir(parents=True)
    binary = Path('.local/compose/5.4.0/docker-compose-linux-aarch64')
    (work / binary).parent.mkdir(parents=True)
    shutil.copy2(INFRA / binary, work / binary)
    route = (INFRA / 'platform/proxy/rehearsal/monino-candidate.caddy').read_bytes()
    if hashlib.sha256(route).hexdigest() != '94c2a18dd298ef715ede1d9d49540e734d62c0e2310fe4592e7e84d2f18fdfa0':
        raise ValueError('Review changed candidate route')
    (lab / 'candidate.caddy').write_bytes(route)
    pin = build(lab / 'controller')
    for name, expected in PINS.items():
        data = (LAB / name).read_bytes()
        if hashlib.sha256(data).hexdigest() != expected:
            raise ValueError('Review changed Infra helper ' + name)
        text = data.decode().replace('2c9459e2514ce4e1220047ac894559c387cb8698090af938e4dac9fc06ebbfaa', pin)
        if name == 'prepare.py':
            text = text.replace("socket.gethostbyname(name) == '127.0.0.1'",
                                "socket.gethostbyname(name) == ('127.0.0.1' if name == 'ghcr.io' else '127.0.0.2')")
        if name == 'listeners.py':
            text = text.replace('127.0.0.1:443:443', '127.0.0.1:18443:443')
            text = text.replace("    Path('new.conf').write_text(text)",
                                '''    text = text.replace('import defaults', 'import defaults' + chr(10)
                        + Path('candidate.caddy').read_text())
    Path('new.conf').write_text(text)''')
            text = text.replace("'--network','edge-monino',*args", "'--network','candidate-entry'")
            text = text.replace("    docker('start','new')",
                                "    docker('network','connect',*args,'edge-monino','new')\n    docker('start','new')")
            text = text.replace("args.extend(['--network-alias', name])", "args.extend(['--alias', name])")
        if name == 'run.sh':
            text = text.replace('steps=(prepare setup parallel)', 'steps=(prepare exercise)')
            text = text.replace('python3 -B tests/register_lab/inputs.py "$tmp/inputs"', 'mkdir "$tmp/inputs"')
            text = text.replace('--pull=false -q', '--pull=false --progress=plain')
            text = text.replace('python3 -B "$step.py"', 'python3 -Bu "$step.py"')
            text = text.replace('moninotools.ru:127.0.0.1', 'moninotools.ru:127.0.0.2')
        (lab / name).write_text(text)
    for path in ('projects/monino-tools-nginx/compose.infra.yaml', 'platform/proxy/Caddyfile',
                 'platform/proxy/rehearsal/nginx.conf'):
        shutil.copyfile(INFRA / path, lab / Path(path).name)
    for name in FILES:
        path = lab / 'template' / name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(sp.check_output(['git', 'show', BASE + ':' + name], cwd=ROOT))
        path.chmod(0o755 if name.endswith('.sh') else 0o644)
    shutil.copyfile(lab / "template/release.env", lab / "accepted.env")
    for name in ('controller_package.py', 'controller_state.py', 'tests/parallel/exercise.py'):
        shutil.copyfile(ROOT / name, lab / Path(name).name)
    for name in ('.next/standalone/.next', '.next/standalone/server.js', '.next/static', 'public'):
        source = user / name
        dest = lab / 'user' / name
        if source.is_dir():
            shutil.copytree(source, dest)
        else:
            shutil.copyfile(source, dest)
    api = sp.check_output(['git','rev-parse',BASE+':api'], cwd=ROOT, text=True).strip()
    for name in (ROOT / 'api/src/database/migrations').glob('[0-9]*.ts'):
        if not name.name.endswith('.spec.ts'):
            dest = lab / 'migrations' / name.stem
            dest.parent.mkdir(exist_ok=True)
            dest.write_bytes(sp.check_output(['git','show',api+':'+str(name.relative_to(ROOT/'api'))],
                                             cwd=ROOT/'api'))
    print('Controller', pin, flush=True)


if __name__ == '__main__':
    if len(sys.argv) != 3 or sys.argv[1] != '--isolated-desktop':
        sys.exit('Expected --isolated-desktop PATH_TO_USER_BUILD')
    with tempfile.TemporaryDirectory() as temp:
        export(Path(temp), Path(sys.argv[2]))
        sys.exit(sp.call(['bash','tests/register_lab/run.sh','--isolated-desktop','--parallel'], cwd=temp))
