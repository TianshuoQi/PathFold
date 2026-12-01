"""Prepare measured storage and a catalog for cost estimation in an owned clone."""
import argparse
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def collector_arguments(args):
    root = args.root.resolve()
    return ['--enumeration', str(root / 'enumeration/result.json'),
        '--prepared-plans', str(root / 'enumeration/all-proposals.json'),
        '--database', str(args.database.resolve()), '--output', str(root / 'catalog'),
        '--runner', str(args.runner.resolve()), '--manifest', '', '--backend', 'native',
        '--materialize-only', '--max-plans', '100000', '--max-views', '4',
        '--max-combinations', '1000000', '--max-rows', '1000000',
        '--runs', '5', '--warmup', '1', '--query-batch-size', '8',
        '--timeout-seconds', '600', '--build-timeout-seconds', '1800',
        *(['--resume'] if args.resume else [])]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--database', type=Path, required=True)
    parser.add_argument('--runner', type=Path, default=ROOT / 'build/examples/cpp/benchmark_index_queries')
    parser.add_argument('--resume', action='store_true')
    args = parser.parse_args(argv)
    from myscripts.measure_index_runtime import main as collect
    # Materialize all candidates and validate the common baseline. Never time
    # every alternative merely to supply the estimated selection model.
    return collect(collector_arguments(args))
