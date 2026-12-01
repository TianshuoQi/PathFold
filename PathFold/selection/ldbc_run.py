"""Serial, checkpointed LDBC single-observation campaign (no warmup or retries)."""
import argparse
import datetime
import fcntl
from pathlib import Path
import subprocess
import sys

from .history import read, save


def run(output, *, timeout=600, build_timeout=1800):
    output = Path(output).resolve()
    with (output / '.campaign.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError('Another controller is already measuring this campaign') from error
        return _run_locked(output, timeout=timeout, build_timeout=build_timeout)


def _run_locked(output, *, timeout=600, build_timeout=1800):
    output = Path(output).resolve()
    session = read(output / 'session.json')
    policies = read(output / 'unique-policies.json')
    baselines = [p for p in policies if not p['selected_count']]
    if len(baselines) != 1:
        raise ValueError('Expected one common empty-index policy')
    policies = baselines + [p for p in policies if p['selected_count']]
    status_path = output / 'execution-status.json'
    status = read(status_path) if status_path.exists() else {}
    if any(value['status'] == 'running' for value in status.values()):
        raise RuntimeError('An active or interrupted single attempt is unresolved; refuse duplicate execution')
    baseline = output / 'measurements' / baselines[0]['id']
    for item in policies:
        identifier = item['id']
        if identifier in status:
            # Failed/abandoned attempts are deliberately never retried.
            continue
        folder = output / 'measurements' / identifier
        if (folder / 'session.json').exists():
            raise ValueError('Untracked existing measurement session: ' + identifier)
        folder.mkdir(parents=True, exist_ok=True)
        command = [sys.executable, '-m', 'myscripts.measure_frozen_index_policy',
            '--policy', item['policy'], '--database', session['database'], '--output', str(folder),
            '--timeout-seconds', str(timeout), '--build-timeout-seconds', str(build_timeout),
            '--query-batch-size', '1']
        if item['selected_count']:
            command += ['--baseline-reference', str(baseline)]
        status[identifier] = {'status': 'running', 'command': command,
            'started_utc': datetime.datetime.now(datetime.timezone.utc).isoformat()}
        save(status_path, status)
        print('START ' + identifier, flush=True)
        with (folder / 'controller.log').open('w') as log:
            result = subprocess.run(command, stdout=log, stderr=subprocess.STDOUT)
        status[identifier].update(status='finished' if result.returncode == 0 else 'failed',
            returncode=result.returncode, finished_utc=datetime.datetime.now(datetime.timezone.utc).isoformat())
        if (folder / 'report.json').exists():
            report = read(folder / 'report.json')
            status[identifier].update(measured_instances=report['measured_instances'],
                unknown_instances=report['unknown_instances'], storage_bytes=report['storage_bytes'],
                budget_feasible=report['budget_feasible'])
        save(status_path, status)
        print('END ' + identifier + ' ' + str(status[identifier]), flush=True)
        if not item['selected_count'] and (not (folder / 'run-completed.json').exists()
                or read(folder / 'report.json')['measured_instances'] != session['request_count']):
            raise RuntimeError('Common baseline incomplete; inspect before starting selected configurations')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--timeout', type=int, default=600)
    parser.add_argument('--build-timeout', type=int, default=1800)
    args = parser.parse_args(argv)
    run(args.output, timeout=args.timeout, build_timeout=args.build_timeout)


if __name__ == '__main__':
    main()
