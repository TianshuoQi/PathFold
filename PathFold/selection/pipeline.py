"""Generate candidates, select by rewrite costs and benchmark selected views."""
import argparse
import json
from pathlib import Path
import shutil
import subprocess
import sys

from .select import digest, read, save

ROOT = Path(__file__).resolve().parents[1]


def interpreter(value):
    # Keep a virtualenv's invocation path: resolving its symlink would select
    # the base interpreter and lose the environment's installed packages.
    return str(Path(value).expanduser().absolute()) if '/' in value else shutil.which(value) or value


def commands(args):
    root = args.output.resolve()
    python = interpreter(args.python)
    solver = interpreter(args.solver_python) if args.solver_python else python
    steps = [
        ('generate', [python, '-m', 'selection', 'generate', '--history', str(args.history.resolve()),
                      '--output', str(root / 'enumeration')]),
        ('materialize', [python, '-m', 'selection', 'materialize', '--root', str(root),
                         '--database', str(args.database.resolve())]),
        ('estimate', [python, '-m', 'selection', 'estimate', '--root', str(root)]),
        ('select', [solver, '-m', 'selection', 'select', '--problem', str(root / 'estimated/problem.json'),
                    '--enumeration', str(root / 'enumeration/result.json'), '--budgets', args.budgets,
                    '--methods', args.methods, '--output', str(root / 'selection')]),
    ]
    return steps


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--history', type=Path, default=ROOT / 'selection/workloads/hetionet-high-frequency.json')
    parser.add_argument('--database', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--python', default=sys.executable)
    parser.add_argument('--solver-python')
    parser.add_argument('--budgets', default='1454080,32000000,128000000')
    parser.add_argument('--methods', default='greedy,exact',
                        help='Comma-separated greedy, exact, frequency, density')
    parser.add_argument('--dry-run', action='store_true', help='Print stages without creating files or opening a database')
    args = parser.parse_args(argv)
    steps = commands(args)
    if args.dry_run:
        print(json.dumps({'stages': steps, 'then': 'benchmark each selected configuration and write summary',
                          'database_executions': 0}, indent=2))
        return
    root = args.output.resolve()
    if root.exists() and any(root.iterdir()):
        parser.error('Use a fresh output directory; staged commands can resume individual stages')
    root.mkdir(parents=True, exist_ok=True)
    save(root / 'pipeline-plan.json', steps)

    def run(label, command):
        print('RUN ' + label, flush=True)
        with (root / (label + '.log')).open('w') as stream:
            subprocess.run(command, cwd=ROOT, stdout=stream, stderr=subprocess.STDOUT, check=True)

    for label, command in steps:
        run(label, command)
    manifest, cache, baseline = [], {}, None
    for row in read(root / 'selection/selection-summary.json'):
        if row.get('selection_status', 'completed') != 'completed':
            continue
        budget, method = row['budget_bytes'], row['method']
        selected_path = root / 'selection' / str(budget) / method / 'deployment-selection.json'
        selected = read(selected_path)
        signature = digest({'views': selected['selected'], 'plans': selected['query_plans']})
        directory = root / 'deployment' / str(budget) / method
        if signature in cache:
            measured = cache[signature]
            if int(read(measured / 'deployment-report.json')['storage_bytes']) > budget:
                raise ValueError('Reused configuration exceeds this budget')
            save(directory / 'deployment-reuse.json', {'source': str(measured), 'configuration_sha256': signature})
        else:
            command = [interpreter(args.python), '-m', 'selection', 'benchmark',
                '--catalog', str(root / 'catalog'), '--selection', str(selected_path),
                '--database', str(args.database.resolve()), '--output', str(directory)]
            if baseline:
                command += ['--source-baseline-reference', str(baseline)]
            run('benchmark-' + str(budget) + '-' + method, command)
            measured = directory
            cache[signature] = measured
            baseline = baseline or measured
        manifest.append({'budget_bytes': budget, 'method': method,
            'measurement_directory': str(measured), 'directory': str(directory),
            'configuration_sha256': signature})
        save(root / 'deployment-manifest.json', manifest)
    from .report import report
    report(root)
