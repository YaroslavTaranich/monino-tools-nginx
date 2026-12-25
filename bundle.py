"""The CI producer and offline verifier share the same bundle format."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess as sp
import sys
import tarfile
import tempfile

BASE = Path('/root/monino-i2')
PARALLEL = 'monino-tools-infra'
PARALLEL_BASE = Path('/root') / PARALLEL


def instance_root(instance, mode):
    if instance == 'default':
        return BASE
    check(instance == 'parallel' and mode == 'infra', 'Invalid release instance or mode')
    return PARALLEL_BASE


def private_path(root, path):
    # Never follow a candidate scaffold into the legacy installation.
    relative = path.relative_to(root)
    for entry in (*reversed(relative.parents), relative):
        part = root / entry
        check(not part.is_symlink(), 'Linked instance path')
        if part.exists() and not part.is_dir():
            check(part.is_file() and part.stat().st_nlink == 1, 'Foreign instance file')


APPS = ('api', 'admin', 'user')
REGISTRY = 'ghcr.io/yaroslavtaranich/monino-tools-'
HEX = r'[0-9a-f]{64}'
FILES = """VERSION release.env docker-compose.yml docker-compose.verify.yml
bundle.py release.py probe.js fixture.js deploy.sh rollback.sh smoke-test.sh
create-backup.sh verify-backup.sh restore-backup.sh remote-backup-lib.sh
upload-remote-backup.sh download-remote-backup.sh rotate-remote-backups.sh
remote-backup-retention.py parse-webdav-list.py test-remote-backup-restore.sh
vhost.d/api.moninotools.ru vhost.d/default vhost.d/moninotools.ru
vhost.d/pgadmin.moninotools.ru""".split()


def check(ok, why):
    if not ok:
        raise ValueError(why)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def digest(path):
    return sha(path.read_bytes())


def versions(folder):
    fields = dict(line.split('=', 1) for line in (folder / 'release.env').read_text().splitlines())
    check(len(fields) == len((folder / 'release.env').read_text().splitlines()) == 8, 'Manifest keys')
    check(re.fullmatch(r'\d+\.\d+\.\d+',fields['INFRA_VERSION']), 'Infra SemVer')
    check(fields['INFRA_VERSION'] == (folder / 'VERSION').read_text().strip(), 'VERSION mismatch')
    check(re.fullmatch(r'\d{4}\.\d{2}\.\d{2}\.\d+', fields['RELEASE_VERSION']), 'CalVer')
    for name in APPS:
        check(re.fullmatch('[a-f0-9]{40}', fields[name.upper() + '_COMMIT']), 'Component SHA')
        check(re.fullmatch(r'\d+\.\d+\.\d+', fields[name.upper() + '_VERSION']), 'Component version')
    check([fields[a.upper() + '_VERSION'].split('.')[0] for a in APPS] == ['2','1','2'],
          'Unsupported client/API combination. Review compatibility and fix forward.')
    return fields


def seal(folder, root, platform, images, migrations, legacy=False):
    data = dict(root=root, platform=platform, images=images, legacy=legacy,
                versions=versions(folder), migrations=migrations, api_contract='gallery-v2',
                files={f: digest(folder / f) for f in FILES})
    path = folder / 'release.json'
    path.write_text(json.dumps(data, sort_keys=True, indent=2) + '\n')
    key = digest(path)
    verify(folder, key, legacy)
    return key


def verify(folder, key, allow_legacy=False):
    check(re.fullmatch(HEX, key) and digest(folder / 'release.json') == key, 'Manifest checksum')
    data = json.loads((folder / 'release.json').read_text())
    check(not folder.is_symlink() and not any(p.is_symlink() for p in folder.rglob('*')), 'Symlink')
    check({str(p.relative_to(folder)) for p in folder.rglob('*') if p.is_file()}
          == set(FILES) | {'release.json'}, 'Unexpected bundle contents')
    check(data['files'] == {f: digest(folder / f) for f in FILES}, 'File checksum')
    check(data['versions'] == versions(folder) and re.fullmatch('[0-9a-f]{40}', data['root']), 'Revision')
    check(data['platform'] in ('linux/amd64','linux/arm64'), 'Platform')
    check(data['api_contract'] == 'gallery-v2', 'API contract')
    check(set(data['images']) == set(APPS), 'Unexpected component')
    check(not data['legacy'] or allow_legacy, 'Legacy target')
    for app in APPS:
        prefix = 'sha256:' if data['legacy'] else REGISTRY + app + '@sha256:'
        check(re.fullmatch(re.escape(prefix) + HEX, data['images'][app]), 'Expected digest for ' + app)
    migrations = data['migrations']
    check(len(migrations) >= 9 and all(re.fullmatch(r'\d{3}-[a-z0-9-]+', k) and re.fullmatch(HEX, v)
                                      for k,v in migrations.items()), 'Migration inventory')
    return data


def package(out, platform, refs):
    sp.run(['./validate-release.sh'], check=True)
    sp.run(['git','diff','--exit-code','--quiet','HEAD','--','release.env','VERSION',*APPS],check=True)
    root = sp.check_output(['git','rev-parse','HEAD'], text=True).strip()
    out.mkdir()
    for name in FILES:
        path = out / name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(sp.check_output(['git','show',root + ':' + name]))
        if path.suffix == '.sh':
            path.chmod(0o755)
    migrations = {}
    for path in sorted(Path('api/src/database/migrations').glob('[0-9]*.ts')):
        if path.name.endswith('.spec.ts'):
            continue
        check("name: '" + path.stem + "'" in path.read_text(), 'Migration name')
        migrations[path.stem] = digest(path)
    print(seal(out, root, platform, dict(zip(APPS, refs)), migrations))


def stage(archive, checksum, key, root, releases):
    check(digest(archive) == checksum and re.fullmatch(HEX,key), 'Untrusted archive')
    releases.mkdir(parents=True, exist_ok=True)
    dest = releases / key
    with tempfile.TemporaryDirectory(dir=releases) as tmp:
        folder = Path(tmp) / 'bundle'
        folder.mkdir()
        with tarfile.open(archive, 'r:gz') as tar:
            for member in tar:
                name = member.name.removeprefix('./')
                if member.isdir() and name in ('.', 'vhost.d'):
                    continue
                check(member.isfile() and name in FILES + ['release.json']
                      and member.size < 1024**2, 'Unexpected archive entry')
                path = folder / name
                path.parent.mkdir(exist_ok=True)
                with path.open('xb') as output:
                    output.write(tar.extractfile(member).read())
                if name.endswith('.sh'):
                    path.chmod(0o700)
        check(verify(folder,key)['root'] == root, 'Wrong root SHA')
        if dest.exists():
            verify(dest,key)
        else:
            folder.rename(dest)


if __name__ == '__main__':
    if sys.argv[1] == 'stage':
        base = instance_root(os.getenv('RELEASE_INSTANCE', 'default'), os.getenv('RELEASE_MODE', 'nginx'))
        if base == PARALLEL_BASE:
            private_path(base, base / 'releases')
        stage(Path(sys.argv[2]),*sys.argv[3:6],base / 'releases')
    else:
        package(Path(sys.argv[1]), sys.argv[2], sys.argv[3:])
