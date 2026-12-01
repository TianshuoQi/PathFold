#!/usr/bin/env python3
"""Verify audit counterexamples and preserved functionality in isolated databases."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import tempfile

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--runner', type=Path, required=True)
parser.add_argument('--case', action='append', dest='cases')
parser.add_argument('--output-dir', type=Path)
parser.add_argument('--timeout', type=int, default=40)
args = parser.parse_args()
archive = Path(__file__).resolve().parent
original = json.loads((archive / 'incremental_audit_cases.json').read_text())
known = {c['case'] for c in original}
if args.cases and not set(args.cases) <= known:
    raise SystemExit('Unknown case: ' + ', '.join(sorted(set(args.cases) - known)))
if args.output_dir:
    output = args.output_dir.resolve()
    output.mkdir(parents=True, exist_ok=False)
else:
    output = Path(tempfile.mkdtemp(prefix='pathfold-incremental-audit-'))
results = []
for original_case in original:
    name = original_case['case']
    if args.cases and name not in args.cases:
        continue
    case = output / name
    case.mkdir()
    actions = json.dumps(original_case['actions'])
    (case / 'input.json').write_text(actions)
    environment = os.environ.copy()
    environment['NEUG_KEEP_EMPTY_FILL_INDEX'] = '1'
    try:
        process = subprocess.run([str(args.runner.resolve()), str(case / 'db')],
                                 input=actions, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 text=True, errors='replace', timeout=args.timeout, env=environment)
        (case / 'stdout.json').write_text(process.stdout)
        (case / 'stderr.log').write_text(process.stderr)
        try:
            responses = json.loads(process.stdout)
        except json.JSONDecodeError:
            responses = []
        checks = []
        for expected in original_case['checks']:
            index, kind = expected['index'], expected['kind']
            actual = responses[index] if index < len(responses) else None
            want = expected['expected']
            if kind == 'rows':
                wanted_rows = [[None if value is None else str(value) for value in row] for row in want]
                passed = actual is not None and actual.get('ok') and actual.get('rows') == wanted_rows
            elif kind == 'row_count':
                passed = actual is not None and actual.get('ok') and len(actual.get('rows', [])) == want
            elif kind == 'ok':
                passed = actual is not None and actual.get('ok') is True
            elif kind == 'error':
                passed = actual is not None and actual.get('ok') is False
            elif kind == 'field':
                passed = actual is not None and actual.get('ok') is True and actual.get(expected['field']) == want
            elif kind == 'cache_generation_increases':
                before = responses[index - 2] if index >= 2 and index - 2 < len(responses) else None
                passed = actual is not None and before is not None and actual['version'] > before['version']
            elif kind in ('reject_invalid_builder_prefix', 'reject_incomplete_recursive_builder'):
                field = expected.get('field', 'accepts_bounded_path_without_aggregate_argument')
                passed = actual is not None and actual.get(field) is False
            else:
                raise RuntimeError('Unknown check type: ' + kind)
            checks.append({'index': index, 'kind': kind, 'passed': bool(passed), 'actual': actual, 'expected': want})
        result = {'case': name, 'exit_code': process.returncode, 'checks': checks}
    except subprocess.TimeoutExpired:
        result = {'case': name, 'timeout': True, 'checks': []}
    results.append(result)
    print(name, result.get('exit_code', 'timeout'), [c['passed'] for c in result['checks']], flush=True)
(output / 'results.json').write_text(json.dumps(results, ensure_ascii=False, indent=2) + '\n')
print('RESULTS', output)
# Every failed behavior or process failure is a regression.
raise SystemExit(1 if any(r.get('exit_code') != 0 or any(not c['passed'] for c in r['checks']) for r in results) else 0)
