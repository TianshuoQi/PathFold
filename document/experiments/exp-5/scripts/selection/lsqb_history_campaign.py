"""Run the fixed LSQB SF1 history protocol in a new, explicitly named directory.

Unlike an archived execution script, this entry point never defaults to an old
campaign or result path. Existing roots and output files are rejected before
any writes or engine calls. Baselines are measured again unless reuse is
explicitly requested and every original compatibility check succeeds.
"""
import argparse
import shutil
import time
from pathlib import Path


DATABASE = Path(__file__).resolve().parents[2] / 'databases/lsqb_sf1'
BUDGETS = '0,1048576,4194304,16777216,67108864,134217728'


def _exists(path):
    return path.exists() or path.is_symlink()


def _overlap(left, right):
    return left == right or left in right.parents or right in left.parents


def _require_new_outputs(prefix):
    for path in (prefix, prefix.with_suffix('.json'), prefix.with_suffix('.csv')):
        if _exists(path):
            raise ValueError('Output path already exists; choose a new output prefix: ' + str(path))


def _arguments(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True,
                        help='New campaign directory; even an existing empty directory is rejected')
    parser.add_argument('--output-prefix', type=Path,
                        help='New JSON/CSV prefix; default: ROOT/report/result')
    parser.add_argument('--reuse-baseline-from', type=Path,
                        help='Explicitly reuse uniform/hotspot baselines from a compatible completed baseline run')
    args = parser.parse_args(argv)
    try:
        requested_root = args.root.expanduser()
        if _exists(requested_root):
            raise ValueError('Campaign root already exists; choose a new directory: ' + str(requested_root))
        args.root = requested_root.resolve()
        if _exists(args.root):
            raise ValueError('Campaign root already exists; choose a new directory: ' + str(args.root))
        requested_output = (args.output_prefix.expanduser() if args.output_prefix
                            else args.root / 'report/result')
        _require_new_outputs(requested_output)
        args.output_prefix = requested_output.resolve()
        _require_new_outputs(args.output_prefix)
        if (_overlap(args.root, DATABASE.resolve()) or
                any(DATABASE.resolve() == path or DATABASE.resolve() in path.parents
                    for path in (args.output_prefix.with_suffix('.json'),
                                 args.output_prefix.with_suffix('.csv')))):
            raise ValueError('Campaign and result paths must be outside the source database')
        if args.reuse_baseline_from:
            args.reuse_baseline_from = args.reuse_baseline_from.expanduser().resolve()
            if not args.reuse_baseline_from.is_dir():
                raise ValueError('Baseline source directory does not exist')
            if _overlap(args.root, args.reuse_baseline_from):
                raise ValueError('New campaign and baseline source directories must be disjoint')
            for path in (args.output_prefix.with_suffix('.json'),
                         args.output_prefix.with_suffix('.csv')):
                if args.reuse_baseline_from == path or args.reuse_baseline_from in path.parents:
                    raise ValueError('Result files must be outside the archived baseline source')
    except ValueError as error:
        parser.error(str(error))
    return args


def _reuse_baseline(target, source):
    from .history import sha
    from .indexed import config, read
    from .select import save
    from myscripts.measure_index_runtime import EngineGuard

    old, new = config(source), config(target)
    keys = ('database', 'database_snapshot', 'engine_digest', 'probe_digest',
            'runs', 'warmup', 'timeout', 'max_rows', 'history_distribution',
            'history_requests', 'history_seed')
    if (any(old[key] != new[key] for key in keys) or
            read(source / 'prepare/job.json')['queries'] != read(target / 'prepare/job.json')['queries'] or
            read(source / 'prepare/sources.json') != read(target / 'prepare/sources.json')):
        raise ValueError('Baseline reuse requires identical engine, source, queries, history and timing protocol')
    guard = EngineGuard(Path(new['runner']))
    if guard.digest != new['engine_digest']:
        raise ValueError('Engine changed before baseline reuse')
    files = {str(path): sha(path) for path in (source / 'baseline').iterdir() if path.is_file()}
    values = read(source / 'baseline/completed.json')
    if len(values) != 9 or any(value.get('median_ms') is None for value in values.values()):
        raise ValueError('Previous baseline is incomplete')
    shutil.copytree(source / 'baseline', target / 'baseline')
    save(target / 'baseline/reused-baseline.json', {
        'source_root': str(source), 'checked_equal_config_fields': keys,
        'queries_and_executions_identical': True, 'source_files_sha256': files,
        'reason': 'Explicit reuse request; identical immutable source, engine and timing protocol.',
        'used_to_choose_indexes': False, 'engine_digest': guard.digest})
    guard.verify(full=True)


def _estimate_uniform(root):
    from .indexed import config, read, probe, estimate
    from .select import save

    cfg = config(root)
    enumeration = read(root / 'plans/native-enumeration.json')
    prepared = read(root / 'plans/prepared.json')
    jobs = [{'id': 'baseline:' + query['id'], 'cypher': query['cypher'],
             'parameter_types': query['parameter_types']}
            for query in enumeration['input']['queries']] + prepared['jobs']
    request = {'schema': str(root / 'catalog/schema.yaml'),
               'stats_path': str(root / 'catalog/statistics.json'),
               'queries': jobs, 'checkpoint_every': 64}
    folder = root / 'estimated'
    if _exists(folder):
        raise ValueError('Fresh metadata stage required')
    # Start a new empty checkpoint, then price every plan through the normal
    # independent-batch validator. No costs are copied from an older campaign.
    raw = probe(Path(cfg['probe']), {**request, 'queries': []}, folder,
                stem='metadata-empty-catalog')
    raw['complete'] = False
    save(folder / 'metadata-input.json', request)
    save(folder / 'metadata-output.json', raw)
    return estimate(root, resume=True)


def main(argv=None):
    args = _arguments(argv)
    # All argument/path checks above are read-only. mkdir is exclusive, so a
    # root created by another process after validation also cannot be reused.
    args.root.mkdir(parents=True, exist_ok=False)
    from .indexed import main as indexed, baseline, estimate, select, measure, report
    from .lsqb_history_report import publish
    from .select import save

    root = args.root
    save(root / 'invocation.json', {
        'entry_point': 'python -m selection.lsqb_history_campaign',
        'root': str(root), 'output_prefix': str(args.output_prefix),
        'reuse_baseline_from': str(args.reuse_baseline_from) if args.reuse_baseline_from else None,
        'protocol': {'dataset': 'lsqb', 'scale': 'SF1', 'queries': 'Q1-Q9 including Q5',
            'requests_per_history': 100000, 'seed': 20261103,
            'histories': ['uniform', 'hotspot'],
            'budgets_bytes': [int(value) for value in BUDGETS.split(',')],
            'methods': ['greedy', 'exact'], 'runs': 3, 'warmup': 1},
        'previous_campaign_costs_reused': False})

    def stage(label, action):
        print('START', label, time.strftime('%Y-%m-%d %H:%M:%S'), flush=True)
        save(root / 'campaign-progress.json', {'status': 'running', 'stage': label,
            'time': time.strftime('%Y-%m-%d %H:%M:%S')})
        result = action()
        print('DONE', label, time.strftime('%Y-%m-%d %H:%M:%S'), flush=True)
        return result

    try:
        for history in ('uniform', 'hotspot'):
            target = root / history
            common = ['--dataset', 'lsqb', '--database', str(DATABASE), '--scale', 'SF1',
                '--include-q5', '--root', str(target), '--history-distribution', history,
                '--history-requests', '100000', '--history-seed', '20261103',
                '--budgets', BUDGETS, '--methods', 'greedy,exact', '--carriers', 'all',
                '--max-views', '3', '--max-plans', '32768', '--max-combinations', '262144',
                '--runs', '3', '--warmup', '1', '--timeout', '600', '--build-timeout', '1800']
            stage(history + ': prepare', lambda common=common: indexed(['prepare', *common]))
            if args.reuse_baseline_from:
                stage(history + ': explicitly reused baseline',
                      lambda target=target, history=history:
                      _reuse_baseline(target, args.reuse_baseline_from / history))
            else:
                stage(history + ': fresh baseline', lambda target=target: baseline(target))
            stage(history + ': generation and budget admission',
                  lambda common=common: indexed(['generate', *common]))
            stage(history + ': hypothetical catalog',
                  lambda common=common: indexed(['materialize', *common]))
        stage('uniform: new metadata costs', lambda: _estimate_uniform(root / 'uniform'))
        stage('hotspot: verified identical metadata costs',
              lambda: estimate(root / 'hotspot', reuse_from=root / 'uniform'))
        for history in ('uniform', 'hotspot'):
            stage(history + ': greedy/exact selection', lambda history=history: select(root / history))
        for history in ('uniform', 'hotspot'):
            stage(history + ': selected deployments', lambda history=history: measure(root / history))
            stage(history + ': fixed manual reference',
                  lambda history=history: measure(root / history, manual=True))
            stage(history + ': report', lambda history=history: report(root / history))
        # Recheck immediately before publishing as well as before preparation.
        _require_new_outputs(args.output_prefix)
        stage('publish', lambda: publish(root, args.output_prefix))
        save(root / 'campaign-progress.json', {'status': 'complete',
            'output_prefix': str(args.output_prefix),
            'time': time.strftime('%Y-%m-%d %H:%M:%S')})
        print('COMPLETE', str(root), flush=True)
    except Exception as error:
        save(root / 'campaign-progress.json', {'status': 'failed', 'error': str(error),
            'time': time.strftime('%Y-%m-%d %H:%M:%S')})
        raise
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
