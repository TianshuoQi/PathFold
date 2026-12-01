"""Check the one index newly selected by the small-budget Hetionet grid."""

import json
import os
from pathlib import Path
import subprocess
import yaml

from selection.check_automatic_rewrites import _verified_witness, candidate_catalog, declared_base_schema
from selection.generated_costs import catalog_fills
from selection.ldbc_runtime_experiment import build_order


root = Path(os.environ.get('VIEW_SELECTION_RUNS', 'selection/runs')).resolve()
campaign = root / 'view-selection-campaign'
source = root / 'generated-selection-v17-inputs-2026-11-06/hetionet'
engine = campaign / 'engine-skylake'
output = campaign / 'small-budgets/hetionet/new-view-audit'
output.mkdir()


def read(file):
    return json.loads(file.read_text())


enumeration = read(source / 'plans/native-enumeration.json')
builds = read(source / 'plans/native-builds.json')
definitions = {row['id']: row for row in enumeration['candidates']}
checked = read(campaign / 'single-part/hetionet/rewrite-audit/summary.json')
grid = read(campaign / 'small-budgets/hetionet/cases.json')['cases']
selected = {i for case in grid for i in case['selected']}
uncovered = selected - {r['index_id'] for r in checked['records']}
assert len(uncovered) == 1
index_id = next(iter(uncovered))
required = {index_id}
while True:
    joined = required | {p for i in required for p in definitions[i].get('requires', ())}
    if joined == required:
        break
    required = joined

schema = declared_base_schema(enumeration, yaml.safe_load((source / 'prepare/schema.yaml').read_text()))
catalog = []
for cid in build_order(sorted(required), enumeration):
    schema, definition = candidate_catalog(schema, definitions[cid], builds[cid])
    catalog.append(dict(definition, id=cid, fills=catalog_fills({cid: builds[cid]})))
queries = [{k: q[k] for k in ('id', 'cypher', 'parameter_types') if k in q}
           for q in enumeration['input']['queries'] if q.get('role') != 'computation_source']
spec = dict(candidates=catalog, queries=queries, stats_path=str(source / 'prepare/statistics.json'))
(output / 'input.json').write_text(json.dumps(spec, indent=2) + '\n')
(output / 'schema.yaml').write_text(yaml.safe_dump(schema, sort_keys=False))
env = dict(os.environ, LD_LIBRARY_PATH=str(engine), NEUG_DISABLE_INDEX_REWRITE='0')
env.pop('NEUG_INDEX_REWRITE_ALLOW_TARGETS', None)
with (output / 'probe.log').open('w') as log:
    subprocess.run(['taskset', '-c', '60', str(engine / 'check_index_rewrites'), '--compile-only',
        '--schema', str(output / 'schema.yaml'), '--input', str(output / 'input.json'),
        '--output', str(output / 'result.json')], stdout=log, stderr=subprocess.STDOUT,
        env=env, check=True, timeout=600)
raw = read(output / 'result.json')
assert raw.get('complete') is True and raw.get('executes_queries') is False
registration = next(r for r in raw['candidates'] if r['id'] == index_id)
witnesses = [q['id'] for q in raw['queries'] if _verified_witness(q, registration, index_id)]
result = dict(index_id=index_id, registered=registration['registered'], witness_queries=witnesses,
              checked_queries=len(queries), status='isolated_catalog_witness' if witnesses else 'no_witness_in_checked_scope')
(output / 'summary.json').write_text(json.dumps(result, indent=2) + '\n')
print(json.dumps(result))
