"""Build or verify the approved controller using only immutable Git blobs."""
import argparse
import hashlib
import json
from pathlib import Path
import stat
import subprocess

COMMIT = '04a97ebb007e4aaac927a13f524372791d1fbe67'
PREVIOUS = 'ac7a31b125f165cb369a72ea4dceb9bb51998ec4'
ROOT = Path(__file__).resolve().parent
MODES = {'bundle.py': 0o644, 'deploy.sh': 0o755, 'release.py': 0o644, 'rollback.sh': 0o755}
MANIFEST = 'controller.json'


def sha(data):
    return hashlib.sha256(data).hexdigest()


def contents(commit=COMMIT):
    if commit not in (COMMIT, PREVIOUS):
        raise ValueError('Unapproved controller revision')
    files = {name: subprocess.check_output(
        ['git', '--no-replace-objects', 'cat-file', 'blob', commit + ':' + name], cwd=ROOT)
        for name in MODES}
    data = {'schema': 'monino-controller/v1', 'commit': commit,
            'files': {name: sha(body) for name, body in files.items()}}
    files[MANIFEST] = (json.dumps(data, sort_keys=True, separators=(',', ':')) + '\n').encode('utf-8')
    return files


def verify(folder, commit=COMMIT):
    expected = contents(commit)
    if (folder.is_symlink() or not folder.is_dir()
            or {p.name for p in folder.iterdir()} != set(expected)):
        raise ValueError('Unexpected controller directory')
    for name, body in expected.items():
        path = folder / name
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) != MODES.get(name, 0o644)
                or info.st_size != len(body) or path.read_bytes() != body):
            raise ValueError('Controller mismatch: ' + name)
    return sha(expected[MANIFEST])


def build(folder, commit=COMMIT):
    files = contents(commit)
    folder.mkdir(mode=0o700)
    for name, body in files.items():
        path = folder / name
        with path.open('xb') as output:
            output.write(body)
        path.chmod(MODES.get(name, 0o644))
    return verify(folder, commit)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['build', 'verify'])
    parser.add_argument('folder', type=Path)
    parser.add_argument('--commit', choices=(COMMIT, PREVIOUS), default=COMMIT)
    args = parser.parse_args()
    try:
        print((build if args.action == 'build' else verify)(args.folder, args.commit))
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        parser.exit(1, f'{error}\n')
