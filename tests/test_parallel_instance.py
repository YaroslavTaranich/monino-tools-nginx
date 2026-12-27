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
        with patch('release.sp.run') as run:
            run.return_value.stdout = b'monino-tools-infra/v1200'
            # Check all three controls before the first ordinary route.
            with self.assertRaisesRegex(ValueError, 'HTTPS mismatch moninotools.ru/$'):
                candidate_smoke()
            self.assertEqual(run.call_count, 4)
            for call in run.call_args_list:
                args = call.args[0]
                host = args[-1].split('/')[2]
                self.assertEqual(args[args.index('--connect-to')+1], host+':443:127.0.0.1:18443')
                self.assertEqual(args[args.index('--noproxy')+1], '*')
                self.assertEqual(args[1], '--disable')
                self.assertNotIn('--insecure', args)
                self.assertNotIn('--location', args)
                self.assertEqual(set(call.kwargs['env']), {'PATH'})

    def test_control_exact_response(self):
        from subprocess import CalledProcessError, CompletedProcess
        good = CompletedProcess([], 0, b'monino-tools-infra/v1200')
        for index in range(3):
            for failure in [b'monino-tools-infra/v1\n200', b'wrong200', b'monino-tools-infra/v1302',
                            b'502', b'503', 28, 60]:
                bad = (CalledProcessError(failure, 'curl') if isinstance(failure, int)
                       else CompletedProcess([], 0, failure))
                with self.subTest(host=index, failure=failure), patch(
                        'release.sp.run', side_effect=[good]*index+[bad]) as run:
                    with self.assertRaises((CalledProcessError, ValueError)):
                        candidate_smoke('api')
                    self.assertEqual(run.call_count, index+1)

    def test_rollback_routes(self):
        for service in ('api', 'admin', 'user', None):
            with patch('release.candidate_get') as get:
                candidate_smoke(service)
                calls = get.call_args_list
                self.assertEqual([c.args[0] for c in calls[:3]],
                                 ['moninotools.ru', 'admin.moninotools.ru', 'api.moninotools.ru'])
                for call in calls[:3]:
                    self.assertEqual(call.args[1], '/.well-known/taranich-infra/monino-candidate')
                    self.assertEqual(call.kwargs['body'], b'monino-tools-infra/v1')
                routes = [c.args[1] for c in calls[3:]]
                self.assertEqual('/' in routes, service not in ('api','user'))
                self.assertEqual('/healthz' in routes, service != 'admin')
                for path in ('/health','/tools','/auth/profile'):
                    self.assertEqual(path in routes, service != 'api')
                if service == 'api':
                    self.assertEqual(calls[3].args, ('moninotools.ru','/google7aa72a5db32a741f.html'))
                    self.assertTrue(calls[3].kwargs['body'])
        with self.assertRaises(ValueError):
            candidate_smoke('unknown')

    def test_foreign_endpoint(self):
        edge = dict(Name='edge-monino',Driver='bridge',Containers={'other':{}})
        with patch('release.run', return_value='[{"Config":{"Labels":{"com.docker.compose.project":"monino-tools-nginx"}}}]'):
            with self.assertRaisesRegex(ValueError,'Legacy project'):
                validate_edge(edge,PARALLEL)

    def test_previous_package(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(build(Path(tmp)/'previous',PREVIOUS),
                             '2c9459e2514ce4e1220047ac894559c387cb8698090af938e4dac9fc06ebbfaa')


class Dependency(unittest.TestCase):
    def setUp(self):
        from types import SimpleNamespace
        self.health = dict(Status='unhealthy', Log=[
            dict(ExitCode=-1, Output='Health check exceeded timeout (10s)') for _ in range(3)])
        self.config = dict(Test=['CMD', 'node', 'probe'], Timeout=10_000_000_000, Retries=3)
        self.items = {
            'user': dict(Id='current-user', State=dict(Health=self.health), Config=dict(Healthcheck=self.config)),
            'api': dict(NetworkSettings=dict(Networks={'edge-monino': dict(IPAddress='172.20.0.5')})),
        }
        self.release = SimpleNamespace(
            host=SimpleNamespace(edge='edge-monino'),
            env=dict(USER_COMMIT='6f99d66dcb3428f91befc5310692c0dc4718285a'),
            services={'user': dict(environment=dict(INTERNAL_API_URL='http://api:3000/'),
                                   healthcheck=dict(test=self.config['Test']))})

    def test_wrong_evidence(self):
        from release import confirm_user_dependency
        for target, change in [(self.health, dict(Status='starting')),
                               (self.health, dict(Log=self.health['Log'][:2])),
                               (self.health['Log'][1], dict(ExitCode=1)),
                               (self.health['Log'][2], dict(Output='connection refused')),
                               (self.config, dict(Test=['CMD', 'true'])),
                               (self.config, dict(Timeout=1)),
                               (self.release.env, dict(USER_COMMIT='a'*40))]:
            with self.subTest(change=change), patch.dict(target, change), patch('release.run') as run:
                with self.assertRaisesRegex(ValueError, 'Unexplained'):
                    confirm_user_dependency(self.release, self.items)
                run.assert_not_called()

    def test_live_evidence_required(self):
        from release import confirm_user_dependency, DEPENDENCY_PROBE
        from subprocess import CalledProcessError, TimeoutExpired
        for result in [CalledProcessError(1, 'docker'), TimeoutExpired('docker', 15), '']:
            with patch('release.run', side_effect=[result]), self.assertRaisesRegex(ValueError, 'not confirmed'):
                confirm_user_dependency(self.release, self.items)
        with patch('release.run', return_value='dependency confirmed') as run:
            confirm_user_dependency(self.release, self.items)
            run.assert_called_once_with('docker', 'exec', '-i', 'current-user', 'node', '-', '172.20.0.5',
                                        input=DEPENDENCY_PROBE, timeout=15)

    def test_wait_for_original_user(self):
        import json
        from release import wait_user_health
        def state(status):
            return json.dumps([dict(State=dict(Status='running', Health=dict(Status=status)))])
        with patch('release.run', side_effect=[state('unhealthy'), state('healthy')]) as run, \
                patch('release.time.sleep') as sleep:
            wait_user_health('original-id')
            sleep.assert_called_once_with(2)
            for call in run.call_args_list:
                self.assertEqual(call.args, ('docker', 'inspect', 'original-id'))
        with patch('release.run', return_value=state('unhealthy')), \
                patch('release.time.monotonic', side_effect=[0, 66]), self.assertRaisesRegex(ValueError, 'recover'):
            wait_user_health('original-id')
