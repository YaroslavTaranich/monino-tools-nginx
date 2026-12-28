import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import release as r


class SchemaPolicy(unittest.TestCase):
    def test_exact_scope(self):
        host = SimpleNamespace(parallel=True)
        args = [host, r.RESTORE_RELEASE, r.RESTORE_INFRA, r.CLEAN_SCHEMA, r.RESTORED_SCHEMA]
        r.check_verified_schema(*args)
        r.check_verified_schema(*args[:-1], r.CLEAN_SCHEMA)
        for pos, value in enumerate(args):
            bad = args.copy()
            bad[pos] = (SimpleNamespace(parallel=False) if pos == 0
                        else value[:-1] + ('1' if value[-1] == '0' else '0'))
            with self.subTest(field=pos), self.assertRaises(ValueError):
                r.check_verified_schema(*bad)
        for forged in ('f'*64, r.RESTORED_SCHEMA):
            with self.assertRaises(ValueError):
                r.check_verified_schema(*args[:3], forged, forged)
        r.check_verified_schema(host, 'a'*64, 'b'*64, 'c'*64, 'c'*64)

    def test_migration_names_checked_before_fingerprinting(self):
        obj = object.__new__(r.Release)
        obj.data = {'migrations': {'expected': 'a'*64}}
        obj.compose = Mock(return_value='unexpected')
        with self.assertRaises(ValueError):
            obj.schema()
        self.assertEqual(obj.compose.call_count, 1)


class ParallelEntry(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        self.marker = base / ('verified-' + r.RESTORE_INFRA)
        self.marker.write_text(r.CLEAN_SCHEMA)
        self.host = Mock(base=base, pending=base/'pending.json', link=base/'current',
                         parallel=True, edge='edge-monino', platform='linux/amd64')
        self.host.state.return_value = {'schema': r.RESTORED_SCHEMA}
        self.target = Mock()
        self.target.schema.return_value = r.RESTORED_SCHEMA
        self.target.migrate.side_effect = AssertionError('unexpected migration')
        for ctx in (patch.dict(os.environ, RELEASE_MODE='infra', RELEASE_INSTANCE='parallel',
                               RELEASE_REF=r.RESTORE_RELEASE, INFRA_REF=r.RESTORE_INFRA),
                    patch.object(r, 'Host', return_value=self.host),
                    patch.object(r, 'Release', return_value=self.target),
                    patch.object(r, 'run', return_value='5.4.0'),
                    patch.object(r, 'space'), patch.object(r, 'check_prepared'),
                    patch.object(r, 'check_restore_stage'),
                    patch.object(r, 'verify', return_value={'platform': 'linux/amd64'}),
                    patch.object(r, 'infra_ref', return_value=r.RESTORE_INFRA)):
            ctx.start()
            self.addCleanup(ctx.stop)

    def test_start_register_deploy_use_real_baseline(self):
        r.main('start-restored')
        self.assertEqual(self.target.start.call_count, len(r.APPS))
        r.main('register')
        self.host.commit.assert_called_once_with(self.target, None, r.RESTORED_SCHEMA)
        r.main('deploy')
        self.host.switch.assert_called_once_with('deploy', r.RESTORE_RELEASE, r.RESTORE_INFRA)
        self.assertEqual(self.marker.read_text(), r.CLEAN_SCHEMA)

    def test_drift_refused_before_start_backup_or_switch(self):
        self.target.schema.return_value = 'd'*64
        self.host.state.return_value = {'schema': 'd'*64}
        for action in ('start-restored', 'register', 'deploy'):
            with self.subTest(action=action), self.assertRaises(ValueError):
                r.main(action)
        self.target.start.assert_not_called()
        self.target.backup.assert_not_called()
        self.host.commit.assert_not_called()
        self.host.switch.assert_not_called()

    def test_change_even_to_other_known_schema_during_operation_fails(self):
        for action in ('start-restored', 'register'):
            self.target.schema.side_effect = [r.RESTORED_SCHEMA, r.CLEAN_SCHEMA]
            with self.subTest(action=action), self.assertRaises(ValueError):
                r.main(action)
        self.host.commit.assert_not_called()


class RegisteredSchema(unittest.TestCase):
    def test_switch_requires_exact_registered_schema_even_if_other_is_known(self):
        import json
        with tempfile.TemporaryDirectory() as tmp:
            host = Mock(base=Path(tmp), parallel=True, project=r.PARALLEL,
                        edge='edge-monino', pending=Path(tmp)/'pending.json')
            host.state.return_value = dict(current='a'*64, previous='b'*64,
                                           current_infra='c'*64, previous_infra='d'*64,
                                           schema=r.RESTORED_SCHEMA)
            current = Mock(key='a'*64, infra='c'*64)
            other = Mock(key='b'*64, infra='d'*64)
            current.services = other.services = {'postgres': {}}
            current.data = other.data = dict(api_contract='api', migrations={}, platform='linux/amd64',
                                             files={n: 'a'*64 for n in r.FILES})
            other.changed.return_value = ['user']
            for action in ('deploy', 'rollback', 'recover'):
                if action == 'recover':
                    host.pending.write_text(json.dumps({'instance': r.PARALLEL, 'from': current.key,
                        'to': other.key, 'from_infra': current.infra, 'to_infra': other.infra,
                        'apps': ['user']}))
                for drift in (r.CLEAN_SCHEMA, 'e'*64):
                    current.schema.return_value = drift
                    with self.subTest(action=action, drift=drift), patch.object(
                            r, 'Release', side_effect=[current, other, other]), patch.object(
                            r, 'space'), self.assertRaisesRegex(ValueError, 'Incompatible database'):
                        r.Host.switch(host, action, other.key, other.infra)
            current.backup.assert_not_called()
            current.start.assert_not_called()
            other.start.assert_not_called()
            other.migrate.assert_not_called()
            host.commit.assert_not_called()
            self.assertTrue(host.pending.exists())
