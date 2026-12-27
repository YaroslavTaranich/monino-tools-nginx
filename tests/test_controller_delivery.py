import json
import os
from pathlib import Path
import shutil
import stat
import subprocess as sp
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from bundle import APPS, FILES, REGISTRY, digest, seal, verify
import controller_package as package
from controller_state import OLD, inspect_state
from release import Host, PROJECT, infra_ref

ROOT = package.ROOT
INFRA = ROOT.parent / 'taranich-infra'
CATALOG = INFRA / 'environments/local/releases' / PROJECT / '2026.12.21.1.json'
MANIFEST_SHA = '51483c6dac2b662ab4377a69b7c3ab8160a5e4ad26dce57c4d41093db8118773'


class Temporary(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()


class Package(Temporary):
    def test_dirty_clone(self):
        clean, dirty, clone = (self.root / name for name in ('clean', 'dirty', 'clone'))
        self.assertEqual(package.build(clean), MANIFEST_SHA)
        sp.check_call(['git', 'clone', '-q', '--local', '--no-hardlinks', '--no-checkout',
                       str(ROOT), str(clone)])
        sp.check_call(['git', 'restore', '--source', package.COMMIT, '--staged', '--worktree', '--',
                       *package.MODES], cwd=clone)
        for name in package.MODES:
            (clone / name).write_bytes(b'dirty')
        changed = sp.check_output(['git', 'diff', '--name-only'], cwd=clone, text=True)
        self.assertEqual(set(changed.splitlines()), set(package.MODES))
        shutil.copyfile(ROOT / 'controller_package.py', clone / 'controller_package.py')
        output = sp.check_output([sys.executable, '-B', 'controller_package.py', 'build', dirty],
                                 cwd=clone, text=True)
        self.assertEqual(output, MANIFEST_SHA + '\n')
        for folder in (clean, dirty):
            self.assertEqual(set(p.name for p in folder.iterdir()), {*package.MODES, 'controller.json'})
            for path in folder.iterdir():
                expected_mode = 0o755 if path.suffix == '.sh' else 0o644
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), expected_mode)
                self.assertEqual(path.read_bytes(), (clean / path.name).read_bytes())
        with self.assertRaises(FileExistsError):
            package.build(clean)

    def test_tampering(self):
        folder = self.root / 'package'
        package.build(folder)
        for name in [*package.MODES, 'controller.json']:
            path = folder / name
            body = path.read_bytes()
            path.write_bytes(bytes([body[0] ^ 1]) + body[1:])
            with self.assertRaises(ValueError):
                package.verify(folder)
            path.write_bytes(body)
        path = folder / 'release.py'
        path.write_bytes(b'foreign')
        manifest = folder / 'controller.json'
        data = json.loads(manifest.read_bytes())
        data['files']['release.py'] = digest(path)
        manifest.write_text(json.dumps(data, sort_keys=True, separators=(',', ':')) + '\n')
        with self.assertRaises(ValueError):
            package.verify(folder)

    def test_directory_contract(self):
        for case in ('symlink', 'hardlink', 'missing', 'mode', 'extra', 'directory', 'root-link'):
            with self.subTest(case=case):
                folder = self.root / case
                package.build(folder)
                path = folder / 'deploy.sh'
                if case in ('symlink', 'hardlink', 'missing'):
                    original = path.rename(self.root / (case + '.sh'))
                    if case == 'symlink':
                        path.symlink_to(original)
                    if case == 'hardlink':
                        os.link(original, path)
                elif case == 'mode':
                    path.chmod(0o644)
                elif case == 'extra':
                    (folder / '.extra').touch()
                elif case == 'directory':
                    (folder / 'sub').mkdir()
                else:
                    alias = self.root / 'alias'
                    alias.symlink_to(folder)
                    folder = alias
                with self.assertRaises(ValueError):
                    package.verify(folder)


class State(Temporary):
    def setUp(self):
        super().setUp()
        self.base = self.root / 'monino-i2'
        self.base.mkdir()
        with patch('release.platform', return_value='linux/amd64'):
            self.nginx = Host(self.base)
            self.infra = Host(self.base, mode='infra')
        self.nginx.envfile.parent.mkdir()
        self.nginx.envfile.write_text('SYNTHETIC=1\n')
        self.schema = 'c' * 64
        self.migrations = {p.stem: digest(p) for p in (ROOT / 'api/src/database/migrations').glob('0*.ts')
                           if not p.name.endswith('.spec.ts')}
        self.images = {app: REGISTRY + app + '@sha256:' + '1'*64 for app in APPS}
        self.overlay = b'# synthetic overlay for offline digest checks\n'
        self.template = self.root / 'template'
        for name in FILES:
            path = self.template / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(sp.check_output(['git', 'show', OLD + ':' + name], cwd=ROOT))

    def release(self, second=False):
        folder = self.root / 'candidate'
        shutil.copytree(self.template, folder)
        images = dict(self.images)
        if second:
            images['user'] = REGISTRY + 'user@sha256:' + '2'*64
        key = seal(folder, OLD, 'linux/amd64', images, self.migrations)
        dest = self.base / 'releases' / key
        dest.parent.mkdir(exist_ok=True)
        folder.rename(dest)
        overlay = self.root / 'overlay'
        overlay.write_bytes(self.overlay)
        ref = infra_ref(verify(dest, key), key, overlay)
        store = self.base / 'infra' / ref
        store.mkdir(parents=True)
        overlay.rename(store / 'compose.infra.yaml')
        resources = {PROJECT + '_app-network': 'a'*64, 'edge-monino': 'b'*64,
                     PROJECT + '_pgdata': '2026-12-23T00:00:00Z',
                     PROJECT + '_static-data': '2026-12-23T00:00:00Z'}
        return SimpleNamespace(key=key, folder=dest, infra=ref, resources=lambda: resources)

    def register(self, target):
        return inspect_state(self.base, 'infra', register=True, key=target.key, ref=target.infra)

    def test_absent_and_broken(self):
        target = self.release()
        with self.assertRaises(ValueError):
            inspect_state(self.base, 'infra')
        with self.assertRaises(ValueError):
            self.register(target)
        (self.base / ('verified-' + target.infra)).write_text(self.schema)
        self.assertIn('prerequisites', self.register(target))
        link = self.infra.link
        self.assertFalse(os.path.lexists(link))
        link.symlink_to(self.base / 'generations' / ('a'*64) / 'current')
        original = os.readlink(link)
        for check in (lambda: self.register(target), lambda: inspect_state(self.base, 'infra')):
            with self.assertRaises(ValueError):
                check()
            self.assertEqual(os.readlink(link), original)

    def test_active_infra_and_downgrade(self):
        current, previous = self.release(), self.release(True)
        self.infra.commit(current, previous, self.schema)
        original = self.infra.link.lstat().st_ino
        self.assertIn('current and previous', inspect_state(self.base, 'infra'))
        for mode, controller in [('nginx', OLD), ('infra', OLD), ('nginx', package.COMMIT)]:
            with self.assertRaises(ValueError):
                inspect_state(self.base, mode, controller)
        with self.assertRaisesRegex(ValueError, 'absent current'):
            self.register(current)
        self.assertEqual(original, self.infra.link.lstat().st_ino)
        (self.base / 'infra' / previous.infra / 'compose.infra.yaml').write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError, 'Infra checksum'):
            inspect_state(self.base, 'infra')

    def test_nginx_old_and_new(self):
        current, previous = self.release(), self.release(True)
        self.nginx.commit(current, previous, self.schema)
        path = self.nginx.link.readlink().parent / 'state.json'
        for controller in (OLD, package.COMMIT):
            inspect_state(self.base, 'nginx', controller)
        state = self.nginx.state()
        del state['mode']
        path.write_text(json.dumps(state))
        inspect_state(self.base, 'nginx')
        with self.assertRaises(ValueError):
            inspect_state(self.base, 'infra')
        with self.assertRaises(ValueError):
            self.register(current)
        (previous.folder / 'release.py').write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError, 'File checksum'):
            inspect_state(self.base, 'nginx')

    def test_pending(self):
        target = self.release()
        self.infra.pending.write_text('{"from":"interrupted"}')
        with self.assertRaisesRegex(ValueError, 'Pending'):
            self.register(target)
        self.infra.commit(target, None, self.schema)
        with self.assertRaisesRegex(ValueError, 'Pending'):
            inspect_state(self.base, 'infra')
        self.assertEqual(self.infra.pending.read_text(), '{"from":"interrupted"}')

    def test_pending_broken_link(self):
        self.infra.pending.symlink_to(self.root / 'missing')
        with self.assertRaisesRegex(ValueError, 'Pending'):
            self.register(self.release())

    def test_first_generation(self):
        self.infra.commit(self.release(), None, self.schema)
        self.assertIn('rollback unavailable', inspect_state(self.base, 'infra'))
        self.infra.envfile.write_text('CHANGED=1')
        with self.assertRaisesRegex(ValueError, 'Runtime env changed'):
            inspect_state(self.base, 'infra')

    def published(self):
        self.images = json.loads(CATALOG.read_bytes())['manifest']['images']
        self.overlay = (INFRA / 'projects' / PROJECT / 'compose.infra.yaml').read_bytes()
        target = self.release()
        self.assertEqual(target.key, '0129d59fc50559f010e5536f3d40653ac07968f2eba5f6404cd738fd700a19e0')
        self.assertEqual(target.infra, '16e95a2cd898b530c10cefd3e063cde3cde6eee0f94ff06e780e36ce892b17e5')
        return target

    @unittest.skipUnless(CATALOG.is_file(), 'local Infra catalog required')
    def test_published_nginx(self):
        self.nginx.commit(self.published(), None, self.schema)
        inspect_state(self.base, 'nginx', OLD)
        inspect_state(self.base, 'nginx')

    @unittest.skipUnless(CATALOG.is_file(), 'local Infra catalog required')
    def test_published_infra(self):
        target = self.published()
        (self.base / ('verified-' + target.infra)).write_text(self.schema)
        self.register(target)
        self.infra.commit(target, None, self.schema)
        inspect_state(self.base, 'infra')
        with self.assertRaisesRegex(ValueError, 'mode mismatch'):
            inspect_state(self.base, 'nginx', OLD)
        checked = sp.run([sys.executable, '-B', str(ROOT / 'controller_state.py'),
                          str(self.base), '--mode', 'infra'], capture_output=True)
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertIn(b'without previous', checked.stdout)

    @unittest.skipUnless(CATALOG.is_file(), 'local Infra catalog required')
    def test_published_parallel_snapshot(self):
        instance = 'monino-tools-infra'
        self.base = self.root / instance
        self.base.mkdir()
        target = self.published()
        env = self.base / 'runtime.env'
        env.write_text('SYNTHETIC=1\n')
        (self.base / ('verified-' + target.infra)).write_text(self.schema)
        inventory = {name.replace(PROJECT, instance): value for name, value in target.resources().items()}
        marker = self.base / 'prepared.json'
        marker.write_text(json.dumps(dict(instance=instance, key=target.key, infra=target.infra,
                                          resources=inventory, env=digest(env))))
        options = dict(instance='parallel', register=True, key=target.key, ref=target.infra)
        inspect_state(self.base, 'infra', **options)
        env.write_text('SYNTHETIC=2\n')
        with self.assertRaisesRegex(ValueError, 'Prepared instance drift'):
            inspect_state(self.base, 'infra', **options)
