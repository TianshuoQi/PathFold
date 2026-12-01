"""Publish current small-grid validation counts to IMPLEMENTATION.md."""

from collections import Counter
import json
import os
from pathlib import Path
import tempfile
import time


root = Path('selection/runs/view-selection-campaign/small-budgets')
document = Path('selection/IMPLEMENTATION.md')
start, end = '<!-- small-budget-progress:begin -->', '<!-- small-budget-progress:end -->'
names = {'hetionet': 'Hetionet', 'lsqb': 'LSQB hotspot', 'ldbc-bi': 'LDBC BI'}
previous = None
while True:
    state = {}
    for dataset, label in names.items():
        folder = root / dataset
        try:
            rows = json.loads((folder / 'results.json').read_text())['results']
        except FileNotFoundError:
            rows = []
        counts = Counter(r['status'] for r in rows)
        state[label] = dict(passed=counts['passed'], pending=counts['pending'] if rows else 20,
            reused=sum(r.get('provenance') == 'identical_previous_physical_configuration' for r in rows),
            failed=counts['failed'], actual_budget_exceeded=counts['actual_budget_exceeded'])
    if state != previous:
        lines = [start, '| Dataset | Passed | Reused | Pending | Failed | Measured over budget |', '|---|---:|---:|---:|---:|---:|']
        lines.extend('| ' + ' | '.join([label, *map(str, counts.values())]) + ' |'
                     for label, counts in state.items())
        lines.append(end)
        original = document.read_text()
        fragment = '\n'.join(lines)
        if start in original:
            choice = original[:original.index(start)] + fragment + original[original.index(end) + len(end):]
        else:
            position = original.index('## Goals and progress of this round')
            choice = original[:position] + '''## Current small-budget measurements

Hetionet and LSQB hotspot use 2, 4, 6, 8 and 16 MB. LDBC BI uses 8, 16, 32, 64 and 128 MB. Historical results with the same physical selection and compliant actual space are reused. New configurations inject the selector compilation result by the original Cypher key; misses fall back to the local heuristic. Formal timing is pinned to CPU 15.

This round reuses independent database copies. DROP INDEX was verified to remove only the registration; materialized columns and relationship tables are cleaned by later DDL. The catalog and actual space are checked after every switch.

''' + fragment + '\n\n' + original[position:]
        with tempfile.NamedTemporaryFile(mode='w', prefix='.small-budget-', dir=document.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(choice)
        try:
            os.chmod(temporary, document.stat().st_mode & 0o777)
            if document.read_text() != original:
                continue
            temporary.replace(document)
        finally:
            temporary.unlink(missing_ok=True)
        print(json.dumps(state, ensure_ascii=False), flush=True)
        previous = state
    if all(row['pending'] == 0 for row in state.values()):
        break
    time.sleep(10)
