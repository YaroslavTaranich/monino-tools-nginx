"""Offline checks for the nginx entry point and the optional Infra overlay."""
import io
import json
from pathlib import Path
import shutil
import subprocess as sp
import sys
import tarfile
import tempfile
import unittest
import zipfile

from bundle import APPS, FILES, REGISTRY, digest, seal, sha

INFRA = Path.cwd().parent / 'taranich-infra'
EDGE = INFRA / 'projects/monino-tools-nginx/compose.infra.yaml'


def model(*files):
    args = ['docker', 'compose', '-p', 'monino-i8-config', '--env-file', 'tests/local.env',
            '-f', 'docker-compose.yml']
    for path in files:
        args.extend(['-f', str(path)])
    import os
    env = dict(PATH=os.environ['PATH'], HOME=os.environ['HOME'], EDGE_NETWORK='i8-check-edge-monino')
    return json.loads(sp.check_output(args + ['config', '--format', 'json'], env=env))


class Topology(unittest.TestCase):
    def test_nginx(self):
        services = model()['services']
        self.assertEqual(set(services), {*APPS, 'postgres', 'pgadmin', 'reverse-proxy', 'letsencrypt'})
        self.assertEqual({p['target'] for p in services['reverse-proxy']['ports']}, {80, 443})
        db_ui = services['pgadmin']
        port, = db_ui['ports']
        self.assertEqual((port['host_ip'], str(port['published'])), ('127.0.0.1', '5050'))
        self.assertFalse(any(k.startswith(('VIRTUAL_', 'LETSENCRYPT_')) for k in db_ui['environment']))
        self.assertEqual(services['user']['environment']['INTERNAL_API_URL'], 'http://api:3000/')
        for app in APPS:
            self.assertNotIn('build', services[app])
            self.assertEqual(services[app]['pull_policy'], 'never')

    @unittest.skipUnless(EDGE.is_file(), 'sibling Infra checkout needed')
    def test_edge(self):
        config = model(EDGE)
        self.assertTrue(config['networks']['edge']['external'])
        self.assertEqual(config['networks']['edge']['name'], 'i8-check-edge-monino')
        services = config['services']
        self.assertEqual(set(services), {*APPS, 'postgres'})
        for name, (memory, cpu) in dict(postgres=(384,.75), api=(384,.8),
                                        admin=(128,.35), user=(320,.65)).items():
            service = services[name]
            self.assertEqual(int(service['mem_limit']), memory * 1024**2)
            self.assertEqual(float(service['cpus']), cpu)
            self.assertEqual(service['logging'], {'driver': 'local',
                             'options': {'max-size': '10m', 'max-file': '3'}})
            self.assertFalse(service.get('ports') or service.get('container_name'))
            self.assertFalse(any(k.startswith(('VIRTUAL_', 'LETSENCRYPT_')) for k in service['environment']))
            self.assertEqual('app-network' in service['networks'], name in ('postgres','api'))
            self.assertEqual('edge' in service['networks'], name != 'postgres')
            if name in APPS:
                self.assertIn('monino-' + name, service['networks']['edge']['aliases'])

    @unittest.skipUnless(EDGE.is_file(), 'sibling Infra checkout needed')
    def test_selection(self):
        sys.path.insert(0, str(INFRA / 'scripts'))
        try:
            from release_manifest import describe, MONINO
            from select_release import check_bundle, validate_source
        finally:
            sys.path.pop(0)
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            for name in FILES:
                (folder / name).parent.mkdir(exist_ok=True)
                shutil.copy2(name, folder / name)
            migrations = {p.stem:digest(p) for p in Path('api/src/database/migrations').glob('0*.ts')
                          if not p.name.endswith('.spec.ts')}
            test_refs = {app:REGISTRY + app + '@sha256:' + sha(app.encode()) for app in APPS}
            commit = sp.check_output(['git','rev-parse','HEAD'], text=True).strip()
            seal(folder, commit, 'linux/amd64', test_refs, migrations)
            archive = io.BytesIO()
            with tarfile.open(fileobj=archive, mode='w:gz') as tar:
                tar.add(folder, arcname='.')
            payload = io.BytesIO()
            with zipfile.ZipFile(payload, 'w') as zip_file:
                zip_file.writestr('monino.tar.gz', archive.getvalue())
            entry = dict(manifest=describe(MONINO, folder), archive_sha256=sha(archive.getvalue()))
            run = dict(head_branch='v' + (folder / 'VERSION').read_text().strip())
            check_bundle(entry, payload.getvalue(), run)
            with self.assertRaises(ValueError):
                check_bundle(entry, payload.getvalue(), dict(head_branch='v0.0.0'))
            entry.update(run_id=42, attempt=2, artifact_id=123)
            repo = dict(full_name='YaroslavTaranich/monino-tools-nginx')
            run.update(id=42, run_attempt=2, path='.github/workflows/ci.yml',
                       repository=repo, head_repository=repo, head_sha=commit,
                       status='completed', conclusion='success', event='workflow_dispatch')
            artifact = dict(id=123, expired=False, name=f'monino-{commit}-42-2',
                            workflow_run=dict(id=42, head_sha=commit), size_in_bytes=payload.tell())
            validate_source(entry, run, artifact)
            with self.assertRaises(ValueError):
                validate_source(entry, dict(run, event='push'), artifact)
            with self.assertRaises(ValueError):
                validate_source(entry, run, dict(artifact, expired=True))
            entry['archive_sha256'] = '0' * 64
            with self.assertRaises(ValueError):
                check_bundle(entry, payload.getvalue(), run)

    def test_publish_refused_before_docker(self):
        import os
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / 'invoked'
            stub = Path(tmp) / 'docker'
            stub.write_text('#!/bin/sh\ntouch "$MARKER"\nexit 1\n')
            stub.chmod(0o755)
            env = dict(PATH=tmp + os.pathsep + os.environ['PATH'], MARKER=str(marker),
                       GITHUB_ACTIONS='true', GITHUB_REF_TYPE='tag',
                       GITHUB_EVENT_NAME='workflow_dispatch', GITHUB_REF_PROTECTED='true',
                       MONINO_PUBLISH='true', PUBLISH_REQUESTED='true')
            for key, value in dict(GITHUB_ACTIONS='false', GITHUB_REF_TYPE='branch',
                                   GITHUB_EVENT_NAME='push', GITHUB_REF_PROTECTED='false',
                                   MONINO_PUBLISH='false', PUBLISH_REQUESTED='false').items():
                with self.subTest(key=key):
                    result = sp.run(['bash', 'ci-images.sh', 'publish'], capture_output=True,
                                    env={**env, key: value})
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(b'Publication disabled', result.stderr)
                    self.assertFalse(marker.exists())
