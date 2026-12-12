#!/usr/bin/env python3
"""Exercise ordinary convergence with lost volatile properties and stable storage."""
import runpy
from pathlib import Path
from types import SimpleNamespace

c = runpy.run_path(str(Path(__file__).with_name('test-convergence.py')))
RuntimeManager = c['RuntimeManager']
convergence = c['convergence']

def check(value):
    if not value:
        raise AssertionError('boot continuity integration failed')

with c['manager_fixture']() as manager:
    manager.snapshot['controlPlane'] = {'ready': True, 'bootPropertiesReady': False}
    original = manager.reconcile_control_plane
    def repair():
        outcome = original()
        if outcome['ok']:
            manager.snapshot['controlPlane']['bootPropertiesReady'] = True
        return outcome
    manager.reconcile_control_plane = repair
    executor = convergence.ConvergenceExecutor(manager, live_acceptance=c['FakeAcceptance'](manager), artifact_builder=c['FakeArtifacts'](manager))
    result = executor.run(skip_build=True)
    check(result['ok'])
    names = [name for name, _ in manager.calls]
    check(names.count('control') == 1)
    check(not ({'start', 'quiesce', 'remove', 'create', 'identity', 'deploy'} & set(names)))
    manager.calls.clear()
    result = executor.run(skip_build=True)
    check(result['ok'])
    check('control' not in [name for name, _ in manager.calls])

with c['manager_fixture']() as manager:
    manager.snapshot['controlPlane'] = {'ready': True, 'bootPropertiesReady': False}
    manager.fail_once['control'] = 'boot_properties_write_unconfirmed'
    result = convergence.ConvergenceExecutor(manager, live_acceptance=c['FakeAcceptance'](manager), artifact_builder=c['FakeArtifacts'](manager)).run(skip_build=True)
    check(result['ok'] is False)
    check(result['error'] == 'boot_properties_write_unconfirmed')

for bootstrap_ok, restore_ok in [(False, True), (True, False), (True, True)]:
    calls = []
    def restore():
        calls.append('restore')
        return {'ok': restore_ok, 'error': 'boot_properties_unverified'}
    manager = SimpleNamespace(
        reconcile_bootstrap=lambda: {'ok': bootstrap_ok, 'transportReady': True, 'controlReady': True},
        data_sentinel=lambda **kwargs: {'ok': True},
        restore_staged_boot=restore)
    result = RuntimeManager.reconcile_control_plane(manager)
    check(result['ok'] is (bootstrap_ok and restore_ok))
    check(calls == (['restore'] if bootstrap_ok else []))

for ready in (True, False):
    with c['manager_fixture']() as manager:
        manager.staged_boot_status = lambda: {'ok': ready}
        result = c['live_observe'].LiveAcceptance(manager).observe(manager, {}, 'doctor', None, None)
        check(result['checks']['bootProperties']['ok'] is ready)
        check(not any(name in {'start', 'identity', 'control'} for name, _ in manager.calls))
print('8 boot convergence, bootstrap, failure and read-only acceptance cases passed')
