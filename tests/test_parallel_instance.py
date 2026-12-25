import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from bundle import BASE, PARALLEL, PARALLEL_BASE, private_path
from controller_package import PREVIOUS, build
from controller_state import inspect_state, OLD, resources
from release import Host, PROJECT, candidate_smoke, validate_edge


class Parallel(unittest.TestCase):
    def test_fixed_paths(self):
        with patch('release.platform', return_value='linux/amd64'):
            host = Host(instance='parallel', mode='infra')
            self.assertFalse(host.test)
            self.assertEqual(host.project, 'monino-tools-infra')
            self.assertEqual(host.base, Path('/root/monino-tools-infra'))
            self.assertEqual(host.envfile, host.base/'runtime.env')
            self.assertEqual(host.link, host.base/'current')
            self.assertEqual(host.backups, host.base/'backups')
            self.assertEqual(host.pending, host.base/'pending.json')
            self.assertEqual(host.edge, 'edge-monino')
            self.assertTrue(host.saved_tag('sha256:'+'a'*64).startswith(PARALLEL+'-saved:'))
            for mode in ('infra', 'nginx'):
                original = Host(mode=mode)
                self.assertEqual((original.project, original.base), (PROJECT, BASE))
                self.assertEqual(original.link, Path('/root/monino-tools-current'))
            for args in [dict(instance='parallel'), dict(mode='infra', instance='other'),
                         dict(mode='infra', instance='parallel', base=Path('/tmp')),
                         dict(mode='infra', instance='parallel', project='monino-i2-'+'a'*20),
                         dict(mode='infra', project=PARALLEL)]:
                with self.assertRaises(ValueError):
                    Host(**args)

    def test_linked_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)/PARALLEL
            base.mkdir()
            original = Path(tmp)/'old'
            original.write_text('unchanged')
            os.link(original, base/'runtime.env')
            (base/'backups').symlink_to(Path(tmp))
            (base/'pending.json').symlink_to(base/'missing')
            for name in ('runtime.env', 'backups/backup', 'pending.json'):
                with self.assertRaises(ValueError):
                    private_path(base, base/name)
            self.assertEqual(original.read_text(), 'unchanged')

    def test_state_downgrade(self):
        for controller in (OLD, PREVIOUS):
            with self.assertRaises(ValueError):
                inspect_state(PARALLEL_BASE, 'infra', controller, instance='parallel')
        with self.assertRaises(ValueError):
            inspect_state(BASE,'infra',instance='parallel')
        inventory = {PARALLEL+'_app-network':'a'*64, 'edge-monino':'b'*64,
                     PARALLEL+'_pgdata':'date', PARALLEL+'_static-data':'date'}
        resources(inventory, PARALLEL)
        with self.assertRaises(ValueError):
            resources(inventory, PROJECT)

    def test_no_public_fallback(self):
        with patch('release.run', side_effect=['200']*4+['401']) as run:
            candidate_smoke()
            self.assertEqual(run.call_count, 5)
            for call in run.call_args_list:
                args = call.args
                host = args[-1].split('/')[2]
                self.assertEqual(args[args.index('--connect-to')+1], host+':443:127.0.0.1:18443')
                self.assertEqual(args[args.index('--noproxy')+1], '*')
                self.assertNotIn('--insecure',args)
                self.assertNotIn('--location',args)
        with patch('release.run',return_value='302') as run:
            with self.assertRaises(ValueError):
                candidate_smoke()
            run.assert_called_once()

    def test_foreign_endpoint(self):
        edge = dict(Name='edge-monino',Driver='bridge',Containers={'other':{}})
        with patch('release.run', return_value='[{"Config":{"Labels":{"com.docker.compose.project":"monino-tools-nginx"}}}]'):
            with self.assertRaisesRegex(ValueError,'Legacy project'):
                validate_edge(edge,PARALLEL)

    def test_previous_package(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(build(Path(tmp)/'previous',PREVIOUS),
                             '2c9459e2514ce4e1220047ac894559c387cb8698090af938e4dac9fc06ebbfaa')
