"""Offline, read-only controller preflight for a trusted local state snapshot."""
import argparse
import json
import os
from pathlib import Path
import re
from types import SimpleNamespace

from bundle import FILES, HEX, PARALLEL, check, digest, instance_root, private_path, verify
from controller_package import COMMIT, PREVIOUS
from release import Host, PROJECT, compatible, infra_ref

OLD = '3f35e1cb5205c8346222e65c677731c8587ecba4'


def checksum(value):
    check(isinstance(value, str) and re.fullmatch(HEX, value), 'Invalid SHA-256')


def plain(path):
    check(path.is_file() and not path.is_symlink(), 'Missing or unsafe file: ' + path.name)


def directory(path):
    check(path.is_dir() and not path.is_symlink(), 'Missing or unsafe directory: ' + path.name)


def bundle(base, key, ref, mode):
    checksum(key)
    directory(base / 'releases')
    folder = base / 'releases' / key
    directory(folder)
    directory(folder / 'vhost.d')
    for name in [*FILES, 'release.json']:
        plain(folder / name)
    data = verify(folder, key, allow_legacy=mode == 'nginx')
    if mode == 'infra':
        checksum(ref)
        directory(base / 'infra')
        directory(base / 'infra' / ref)
        overlay = base / 'infra' / ref / 'compose.infra.yaml'
        plain(overlay)
        check(infra_ref(data, key, overlay) == ref, 'Infra checksum')
    else:
        check(ref is None, 'Unexpected Infra reference')
    return SimpleNamespace(data=data)


def resources(values, project):
    networks = (project + '_app-network', 'edge-monino')
    volumes = (project + '_pgdata', project + '_static-data')
    check(isinstance(values, dict) and set(values) == set(networks + volumes), 'Resource inventory')
    for name in networks:
        checksum(values[name])
    check(values[networks[0]] != values[networks[1]], 'Duplicate network ID')
    for name in volumes:
        check(isinstance(values[name], str) and values[name].strip(), 'Missing volume creation time')


def inspect_state(base, mode, controller=COMMIT, *, instance='default', register=False, key=None, ref=None):
    """Use the controller's production paths without Host.__init__ contacting Docker."""
    check(mode in ('nginx', 'infra') and controller in (OLD, PREVIOUS, COMMIT), 'Unsupported mode or controller')
    check(controller != OLD or mode == 'nginx', 'Old controller cannot manage Infra')
    instance_root(instance, mode)
    parallel = instance == 'parallel'
    if parallel:
        check(controller == COMMIT and base.name == PARALLEL, 'Parallel controller or root mismatch')
    else:
        check(base.name != PARALLEL, 'Explicit parallel instance required')
    directory(base)
    base = base.resolve(strict=True)
    link = base / 'current' if parallel else base.parent / 'monino-tools-current'
    env = base / 'runtime.env' if parallel else base.parent / PROJECT / '.env'
    if parallel:
        for name in ('runtime.env', 'backups', 'checks', 'lock', 'prepared.json', 'pending.tmp'):
            private_path(base, base / name)
    check(not os.path.lexists(base / 'pending.json'), 'Pending operation: reconcile before switching')
    if register:
        check(mode == 'infra' and not os.path.lexists(link), 'Register requires Infra and absent current')
        plain(env)
        bundle(base, key, ref, mode)
        marker = base / ('verified-' + ref)
        plain(marker)
        checksum(marker.read_text())
        if parallel:
            plain(base / 'prepared.json')
            prepared = json.loads((base / 'prepared.json').read_text())
            resources(prepared['resources'], PARALLEL)
            check(prepared == dict(instance=PARALLEL, key=key, infra=ref, env=digest(env),
                                   resources=prepared['resources']), 'Prepared instance drift')
        return 'Register prerequisites present. Live checks and backup still required.'

    check(key is None and ref is None, 'Unexpected register parameters')
    check(link.is_symlink(), 'Expected existing current symlink')
    dest = Path(os.readlink(link))
    check(dest.parent.parent == base / 'generations' and dest.name == 'current', 'Foreign current')
    directory(base / 'generations')
    directory(dest.parent)
    check(dest.is_symlink(), 'Missing generation pointer')
    plain(dest.parent / 'state.json')
    plain(env)
    host = SimpleNamespace(parallel=parallel, base=base, link=link, envfile=env, mode=mode, edge=mode == 'infra')
    state = Host.state(host)
    fields = {'current', 'previous', 'schema', 'env'}
    if mode == 'infra':
        fields.update(('mode', 'current_infra', 'previous_infra', 'resources', 'generation'))
        check(re.fullmatch('[a-f0-9]{24}', state['generation']), 'Invalid generation')
        if parallel:
            fields.add('instance')
        resources(state['resources'], PARALLEL if parallel else PROJECT)
    else:
        check(re.fullmatch('[a-f0-9]{24}', dest.parent.name), 'Invalid nginx generation')
        if 'mode' in state:
            fields.add('mode')
    check(set(state) == fields, 'Unexpected state fields')
    checksum(state['schema'])
    current = bundle(base, state['current'], state.get('current_infra'), mode)
    check(os.readlink(dest) == str(base / 'releases' / state['current']), 'Indirect current')
    if state['previous'] is None:
        check(state.get('previous_infra') is None, 'Orphan previous Infra reference')
        return 'Compatible state without previous. Application rollback unavailable.'
    check((state['current'], state.get('current_infra')) !=
          (state['previous'], state.get('previous_infra')), 'Duplicate release pair')
    previous = bundle(base, state['previous'], state.get('previous_infra'), mode)
    compatible(current, previous)
    return 'Compatible current and previous. Live checks still required.'


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('base', type=Path)
    parser.add_argument('--mode', required=True, choices=['nginx', 'infra'])
    parser.add_argument('--controller', choices=[COMMIT, PREVIOUS, OLD], default=COMMIT)
    parser.add_argument('--instance', choices=['default', 'parallel'], default='default')
    parser.add_argument('--register', action='store_true')
    parser.add_argument('--release-ref')
    parser.add_argument('--infra-ref')
    args = parser.parse_args()
    try:
        print(inspect_state(args.base, args.mode, args.controller, register=args.register,
                            instance=args.instance, key=args.release_ref, ref=args.infra_ref))
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, AttributeError) as error:
        parser.exit(1, f'Blocked: {error}\n')
