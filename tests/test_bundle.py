import tarfile
from pathlib import Path
import shutil
import tempfile
import unittest
from types import SimpleNamespace
from bundle import APPS, FILES, REGISTRY, digest, seal, verify, stage
from release import Release, compatible, ticket


class Tests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.path = Path(root.name)
        for name in FILES:
            (self.path / name).parent.mkdir(exist_ok=True)
            shutil.copy2(name,self.path / name)
        self.images = {a:REGISTRY+a+'@sha256:'+'1'*64 for a in APPS}
        self.migrations = {p.stem:digest(p) for p in Path('api/src/database/migrations').glob('0*.ts')
                           if not p.name.endswith('.spec.ts')}
        self.key = seal(self.path,'a'*40,'linux/amd64',self.images,self.migrations)

    def test_stage(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / 'release.tar.gz'
            with tarfile.open(archive,'w:gz') as output:
                output.add(self.path,arcname='.')
            releases = Path(tmp) / 'releases'
            for _ in range(2):
                stage(archive,digest(archive),self.key,'a'*40,releases)
            with self.assertRaises(ValueError):
                stage(archive,digest(archive),self.key,'b'*40,releases)
            with tarfile.open(archive,'w:gz') as output:
                output.add(self.path / 'VERSION',arcname='../outside')
            with self.assertRaises(ValueError):
                stage(archive,digest(archive),self.key,'a'*40,releases)
            self.assertFalse((releases / 'outside').exists())

    def test_corrupt(self):
        verify(self.path,self.key)
        with self.assertRaises(ValueError):
            verify(self.path,'b'*64)
        (self.path / 'docker-compose.yml').write_text('')
        with self.assertRaises(ValueError):
            verify(self.path,self.key)

    def test_bad_refs(self):
        for ref in [REGISTRY+'api:latest',self.images['user'],'sha256:'+'2'*64]:
            with self.assertRaises(ValueError):
                seal(self.path,'a'*40,'linux/amd64',dict(self.images,api=ref),self.migrations)
        with self.assertRaises(ValueError):
            seal(self.path,'a'*39,'linux/amd64',self.images,self.migrations)

    def test_versions(self):
        path = self.path / 'release.env'
        original = path.read_text()
        for change in ['API_VERSION=3.0.0','USER_COMMIT=bad']:
            path.write_text(''.join(change+'\n' if line.startswith(change.split('=')[0]+'=') else line
                                    for line in original.splitlines(True)))
            with self.assertRaises(ValueError):
                seal(self.path,'a'*40,'linux/amd64',self.images,self.migrations)

    def test_extra(self):
        (self.path / '.env').touch()
        with self.assertRaises(ValueError):
            verify(self.path,self.key)

    def test_history(self):
        data = verify(self.path,self.key)
        with self.assertRaises(ValueError):
            compatible(SimpleNamespace(data=data),SimpleNamespace(data=dict(data,migrations={})))

    def test_cleanup_id(self):
        for value in ['../1','0','current','/tmp','']:
            with self.assertRaises(ValueError):
                ticket(self.path,value)

    def test_degraded_service(self):
        rel = object.__new__(Release)
        rel.host = SimpleNamespace(project='fixture', edge=None)
        rel.ids = {a:a for a in APPS}
        rel.services = {a:dict(labels={},environment={}) for a in APPS}
        items = {a:dict(Id=a,Image=a,State=dict(Status='running',Health=dict(Status='healthy')),
                        HostConfig={}, Config=dict(Labels={'com.docker.compose.project':'fixture',
                            'com.docker.compose.service':a},Env=[]),Mounts=[],
                        NetworkSettings=dict(Networks={'fixture_app-network':{}}))
                 for a in (*APPS,'postgres')}
        items['postgres']['Mounts'].append(dict(Name='fixture_pgdata',Destination='/var/lib/postgresql/data'))
        items['api']['Mounts'].append(dict(Name='fixture_static-data',Destination='/app/static'))
        rel.inspect = lambda *args:items
        items['admin']['State']['Health']['Status']='unhealthy'
        with self.assertRaises(ValueError):
            rel.live()
        rel.live(require_app_health=False)
        rel.live(replacing='admin')
        with self.assertRaisesRegex(ValueError, 'Unhealthy admin'):
            rel.live(replacing='user')
        for status in ('exited', 'paused', 'restarting'):
            items['admin']['State']['Status'] = status
            with self.assertRaisesRegex(ValueError, 'Not running admin'):
                rel.live(replacing='admin')
        items['admin']['State']['Status'] = 'running'
        items['postgres']['State']['Health']['Status']='unhealthy'
        with self.assertRaises(ValueError):
            rel.live(require_app_health=False)

    def test_workflow(self):
        ci = Path('.github/workflows/ci.yml').read_text()
        self.assertIn('default: false',ci)
        self.assertIn("github.event_name == 'workflow_dispatch' && inputs.publish && github.ref_type == 'tag' && github.ref_protected && vars.MONINO_PUBLISH == 'true'",ci)
        self.assertNotIn('VPS_',ci)
        ops = Path('user/.github/workflows/deploy.yml').read_text()
        self.assertEqual(ops.count('cron:'),2)
        self.assertNotIn(' build ',ops)
        self.assertNotIn('prune',ops)
