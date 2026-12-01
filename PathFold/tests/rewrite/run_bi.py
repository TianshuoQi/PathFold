"""Run focused BI regressions with every artifact under one output directory.

Use the intended NeuG Python binding on PYTHONPATH. Example:
  python -B tests/rewrite/run_bi.py --output $PATHFOLD_WORK_DIR/validation/my-bi-run
"""
import argparse
import os
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'myscripts'))
from run_neug_exp1_baseline import disk

TESTS = (
    'test_bi14_presence', 'test_bi15_online_weights', 'test_bi17_optional_sum', 'test_bi_parameter_casts', 'test_bi_location_rewrites',
    'test_bi_windowed_edges', 'test_indexed_aggregate_set',
    'test_weighted_count_guards', 'test_weighted_first_step', 'test_weighted_target_scan',
    'test_parameterized_rewrites', 'test_bi_measurement_adapter',
)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    root = disk(args.output)
    root.mkdir(parents=True, exist_ok=False)
    for name in ('tmp', 'cache', 'logs'):
        disk(root / name).mkdir()
    env = dict(os.environ)
    env.update({key: str(root / 'tmp') for key in ('TMPDIR', 'TMP', 'TEMP')})
    env.update(PYTHONDONTWRITEBYTECODE='1', XDG_CACHE_HOME=str(root / 'cache'),
               PYTHONPYCACHEPREFIX=str(root / 'cache'), GLOG_log_dir=str(root / 'logs'))
    suite = Path(__file__).resolve().parent
    # Each module has its own process so a failed native teardown cannot hide
    # which test failed or poison subsequent database fixtures.
    failed = []
    for name in TESTS:
        with (root / 'logs' / (name + '.log')).open('w') as log:
            result = subprocess.run([sys.executable, '-B', str(suite / (name + '.py')), '-v'],
                                    cwd=root, env=env, stdout=log, stderr=subprocess.STDOUT)
        if result.returncode:
            failed.append(name)
    if failed:
        raise RuntimeError(f'Failed modules: {failed}; logs: {root / "logs"}')
    print(f'Passed {len(TESTS)} modules; logs: {root / "logs"}')


if __name__ == '__main__':
    main()
