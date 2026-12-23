import copy
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

from release import Host, Release, fingerprint, validate_model
from test_i8 import EDGE, model


class Controller(unittest.TestCase):
    def test_explicit_mode(self):
        with patch('release.platform', return_value='linux/arm64'):
            self.assertIsNone(Host().edge)
            self.assertEqual(Host(mode='infra').edge, 'edge-monino')
            for mode in ('', 'edge', 'auto'):
                with self.assertRaises(ValueError):
                    Host(mode=mode)

    def test_old_state_and_generation(self):
        with tempfile.TemporaryDirectory() as tmp, patch('release.platform', return_value='linux/arm64'):
            base = Path(tmp)
            project = 'monino-i2-'+'a'*20
            old = Host(base,project)
            old.envfile.touch()
            target = SimpleNamespace(key='a'*64, folder=base/'releases'/('a'*64),
                                     infra='b'*64, resources=lambda:{})
            target.folder.mkdir(parents=True)
            old.commit(target,None,'schema')
            path = next(base.glob('generations/*/state.json'))
            state = old.state()
            del state['mode']
            path.write_text(json.dumps(state))
            self.assertEqual(old.state(),state)
            shared = Host(base,project,'infra')
            with self.assertRaisesRegex(ValueError,'mode mismatch'):
                shared.state()
            shared.commit(target,None,'schema')
            self.assertEqual(shared.state()['current_infra'],target.infra)
            with self.assertRaisesRegex(ValueError,'mode mismatch'):
                old.state()
            state = shared.state()
            path = base/'generations'/fingerprint(state)/'state.json'
            state['previous'] = 'f'*64
            path.write_text(json.dumps(state))
            with self.assertRaisesRegex(ValueError,'Generation checksum'):
                shared.state()

    @unittest.skipUnless(EDGE.is_file(),'sibling Infra checkout needed')
    def test_model_drift(self):
        config = model(EDGE)
        host = SimpleNamespace(edge='i8-check-edge-monino',project='monino-i8-config',test=False)
        validate_model(host,config)
        for change in (
            lambda m:m.update(name='other'),
            lambda m:m['networks']['edge'].update(name='foreign'),
            lambda m:m['volumes']['pgdata'].update(name='foreign'),
            lambda m:m['services'].update(pgadmin={}),
            lambda m:m['services']['postgres']['networks'].update(edge={}),
            lambda m:m['services']['user']['networks'].clear(),
            lambda m:m['services']['admin']['networks']['edge'].update(aliases=['wrong']),
            lambda m:m['services']['api'].update(ports=[{'target':3000}]),
            lambda m:m['services']['api']['environment'].update(VIRTUAL_HOST=''),
            lambda m:m['services']['admin']['environment'].update(LETSENCRYPT_HOST='old'),
            lambda m:m['services']['api']['volumes'][0].update(source='pgdata'),
        ):
            mutated = copy.deepcopy(config)
            change(mutated)
            with self.assertRaises(ValueError):
                validate_model(host,mutated)

    def test_live_connections(self):
        rel = object.__new__(Release)
        rel.host = SimpleNamespace(edge='edge-monino',project='lab')
        resources = {'edge-monino':'edge-id', 'lab_app-network':'private-id'}
        item = dict(Name='/lab-user-1', HostConfig={}, Mounts=[],
                    Config=dict(Labels={'com.docker.compose.project':'lab',
                                        'com.docker.compose.service':'user'},Env=[]),
                    NetworkSettings=dict(Networks={'edge-monino':dict(NetworkID='edge-id',
                        Aliases=['user','monino-user','lab-user-1'])}))
        rel.connections('user',item,resources)
        for change in (
            lambda i:i['Config']['Labels'].update({'com.docker.compose.project':'other'}),
            lambda i:i['Config']['Env'].append('VIRTUAL_PORT=80'),
            lambda i:i['HostConfig'].update(PortBindings={'80/tcp':[{}]}),
            lambda i:i['NetworkSettings']['Networks']['edge-monino'].update(NetworkID='wrong'),
            lambda i:i['NetworkSettings']['Networks']['edge-monino']['Aliases'].append('monino-api'),
            lambda i:i['Mounts'].append(dict(Type='bind')),
        ):
            mutated = copy.deepcopy(item)
            change(mutated)
            with self.assertRaises(ValueError):
                rel.connections('user',mutated,resources)
