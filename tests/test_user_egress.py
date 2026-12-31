from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest

from release import EGRESS, PARALLEL, Release, check_egress, egress_pin, validate_model
from test_i8 import EDGE, model

OVERLAY = EDGE.with_name('compose.user-egress.yaml')
PIN = 'a' * 64


class UserEgress(unittest.TestCase):
    @unittest.skipUnless(OVERLAY.is_file(), 'sibling Infra checkout needed')
    def test_profile(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            self.assertIsNone(egress_pin(base))
            overlay = base / OVERLAY.name
            overlay.write_bytes(OVERLAY.read_bytes())
            with self.assertRaises(ValueError):
                egress_pin(base)
            (base / 'user-egress.id').write_text(PIN + '\n')
            self.assertEqual(egress_pin(base), PIN)
            overlay.write_bytes(overlay.read_bytes() + b'\n')
            with self.assertRaises(ValueError):
                egress_pin(base)

    @unittest.skipUnless(OVERLAY.is_file(), 'sibling Infra checkout needed')
    def test_model(self):
        config = model(EDGE, OVERLAY)
        host = SimpleNamespace(edge='i8-check-edge-monino', project='monino-i8-config',
                               test=False, egress_id=PIN)
        validate_model(host, config)
        for app in ['api', 'admin', 'postgres']:
            nets = config['services'][app]['networks']
            nets['user-egress'] = {}
            with self.assertRaises(ValueError):
                validate_model(host, config)
            del nets['user-egress']
        with self.assertRaises(ValueError):
            validate_model(host, model(EDGE))
        host.egress_id = None
        with self.assertRaises(ValueError):
            validate_model(host, config)

    def test_exclusive_network(self):
        n = dict(Name=EGRESS, Id=PIN, Driver='bridge', Internal=False,
                 Labels={'taranich.purpose': EGRESS},
                 Containers={'cid': {'Name': PARALLEL + '-user-1'}})
        check_egress(n, PIN)
        for change in [dict(Id='c'*64), dict(Name='foreign'), dict(Internal=True),
                       dict(Containers={'bad': {'Name': 'foreign'}}), dict(Labels={})]:
            with self.assertRaises(ValueError):
                check_egress({**n, **change}, PIN)

    def test_running_user(self):
        host = SimpleNamespace(edge='edge-monino', project=PARALLEL, egress_id=PIN)
        release = SimpleNamespace(host=host)
        item = {'Name': '/'+PARALLEL+'-user-1', 'Config': {'Env': [], 'Labels': {
            'com.docker.compose.project': PARALLEL, 'com.docker.compose.service': 'user'}},
            'HostConfig': {}, 'Mounts': [], 'NetworkSettings': {'Networks': {
                host.edge: dict(NetworkID='edge', Aliases=['monino-user', 'user']),
                EGRESS: dict(NetworkID=PIN)}}}
        resources = {host.edge: 'edge'}
        Release.connections(release, 'user', item, resources)
        nets = item['NetworkSettings']['Networks']
        nets[EGRESS]['NetworkID'] = 'replacement'
        with self.assertRaises(ValueError):
            Release.connections(release, 'user', item, resources)
        del nets[EGRESS]
        with self.assertRaises(ValueError):
            Release.connections(release, 'user', item, resources)
