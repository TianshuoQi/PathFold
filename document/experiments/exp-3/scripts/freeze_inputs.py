#!/usr/bin/env python3
"""Freeze SF1 benchmark SQL without editing the source queries."""
import argparse
import datetime as dt
import importlib.util
import hashlib
import json
from pathlib import Path
import re
import sys

DOCS = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(DOCS / 'experiments/_shared/scripts/benchmark'))
_args = argparse.ArgumentParser(description=__doc__)
_args.add_argument('--out', type=Path, required=True,
                   help='manifest in a new directory outside the repository')
OUT = _args.parse_args().out.expanduser().resolve()
if DOCS == OUT or DOCS in OUT.parents:
    raise ValueError(f'frozen inputs must be outside the repository: {OUT}')
if OUT.exists():
    raise ValueError(f'use a new manifest path instead of overwriting frozen inputs: {OUT}')
spec = importlib.util.spec_from_file_location('make_exp3_sf1_manifest', DOCS / 'experiments/exp-3/scripts/make_exp3_sf1_manifest.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)

def render_outside_quotes(sql: str, params: dict) -> str:
    result = []
    quote = None
    i = 0
    while i < len(sql):
        ch = sql[i]
        if quote:
            result.append(ch)
            i += 1
            if ch == '\\' and quote != '`' and i < len(sql):
                result.append(sql[i]); i += 1
            elif ch == quote:
                if i < len(sql) and sql[i] == quote:
                    result.append(sql[i]); i += 1
                else:
                    quote = None
            continue
        if ch in "'\"`":
            quote = ch; result.append(ch); i += 1; continue
        if sql.startswith('//', i):
            end = sql.find('\n', i)
            if end < 0: end = len(sql)
            result.append(sql[i:end]); i = end; continue
        if ch == '$':
            matched = re.match(r'\$([A-Za-z_]\w*)', sql[i:])
            if matched:
                key = matched[1]
                if key not in params: raise ValueError(f'missing ${key}')
                result.append(module.cypher_value(params[key]))
                i += len(matched[0]); continue
        result.append(ch); i += 1
    if quote: raise ValueError('unclosed quoted query text')
    return ''.join(result)

module.render_dollars = render_outside_quotes
_original_render_query = module.render_query

def render_current_query(workload, path, parameters, tpch_params, sql_override=None):
    if workload == 'finbench' and sql_override is None:
        sql_override = path  # use the delivered NeuG query, not the old figure reference
    if workload == 'bi' and path.stem in {'bi-2', 'bi-13'}:
        selected = module.rw.workload_for_query_set(module.rw.WORKLOADS['bi-sf1'], 'baseline')
        relative = module.rw.rel_path(selected, path)
        matched = module.rw.experiment_rows_for_query(selected, relative, parameters['bi'])
        chosen = next((row for row in matched if row['sample_index'] == 1), None)
        if chosen is None:
            raise ValueError(f'missing BI sample 1: {relative}')
        row_params, row_display = module.rw.parse_experiment_params(selected, relative, chosen)
        defaults = module.rw.default_params_for('bi-sf1')
        defaults.update(module.EXTRA_BI_DEFAULTS)
        bound = {**defaults, **row_params}
        display = {**defaults, **row_display}
        if path.stem == 'bi-2':
            start = dt.datetime.fromisoformat(str(row_display['date']).replace('Z', '+00:00'))
            windows = {'windowStart': start, 'windowMid': start + dt.timedelta(days=100),
                       'windowEnd': start + dt.timedelta(days=200)}
            bound.update(windows); display.update(windows)
        prepared, error = module.rw.prepare_query_run(
            selected, path, 'execute', False, None, None, None, 1, 1,
            parameter_override=(bound, display))
        if error or prepared is None:
            raise ValueError(f'cannot render BI sample 1 {relative}: {error}')
        return render_outside_quotes(prepared['runnable'], prepared['params']), 'sample_index=1'
    return _original_render_query(workload, path, parameters, tpch_params, sql_override)

module.render_query = render_current_query
sys.argv = [str(DOCS / 'experiments/exp-3/scripts/make_exp3_sf1_manifest.py'), '--out', str(OUT)]
module.main()
manifest = json.loads(OUT.read_text())
selected = []
for case in manifest['cases']:
    if case['workload'] == 'lsqb' and case['query'] == 'q8':
        (OUT.parent / case['sql_path']).unlink()
        continue
    if case['workload'] == 'finbench':
        # Keep the current NeuG SQL parameterized; FILL's two rewrite passes
        # depend on the original $parameter expressions.
        source = DOCS / 'NeuG/queries/optimized/finbench' / (case['query'] + '.cypher')
        baseline_source = DOCS / 'NeuG/queries/baseline/finbench' / (case['query'] + '.cypher')
        if source.read_bytes() != baseline_source.read_bytes():
            raise ValueError(f'FinBench query texts differ: {case["query"]}')
        workload = module.rw.workload_for_query_set(module.rw.WORKLOADS['finbench-sf1'], 'optimization')
        rel = module.rw.rel_path(workload, source)
        rows = module.rw.load_experiment_rows(module.PARAMETERS['finbench'])
        matched = module.rw.experiment_rows_for_query(workload, rel, rows)
        chosen = next((row for row in matched if row['sample_index'] == 1), None)
        if chosen is None:
            raise ValueError(f'missing FinBench sample 1: {rel}')
        params, display = module.rw.parse_experiment_params(workload, rel, chosen)
        prepared, error = module.rw.prepare_query_run(
            workload, source, 'execute', False, None, None, None, 1, 1,
            parameter_override=(params, display))
        if error or prepared is None:
            raise ValueError(f'cannot prepare FinBench sample 1 {rel}: {error}')
        sql_file = OUT.parent / case['sql_path']
        sql_file.write_text(prepared['runnable'] + '\n')
        case['sql_sha256'] = hashlib.sha256(sql_file.read_bytes()).hexdigest()
        case['runtime_parameters'] = prepared['params']
        case['parameter'] = 'sample_index=1'
        case['parameter_source_path'] = str(module.PARAMETERS['finbench'].relative_to(DOCS))
        case['parameter_source_sha256'] = hashlib.sha256(module.PARAMETERS['finbench'].read_bytes()).hexdigest()
        case['optimized_source_query_path'] = str(source.relative_to(DOCS))
        case['optimized_source_query_sha256'] = hashlib.sha256(source.read_bytes()).hexdigest()
    if case['workload'] == 'lsqb' and case['query'] == 'q3':
        case['expected_indexes'] = ['fill_Person_countryId']
    case['id'] = f"{case['workload']}-{case['query'].replace('-', '')}"
    if case['id'] == 'bi-bi15': case['allow_pattern_agg_variables'] = True
    if case['id'] in {'bi-bi19', 'bi-bi20'}: case['allow_weighted_path_variables'] = True
    selected.append(case)
parameters = {name: module.rw.load_experiment_rows(path)
              for name, path in module.PARAMETERS.items()}
tpch_params = module.tpch.load_params('1', 1)
for query, index_path, expected in (
    ('bi-4', 'NeuG/queries/index/ldbc-bi/bi9/index.cypher',
     ['fill_ROOT_POST_variableLength']),
    ('bi-15', 'NeuG/queries/index/ldbc-bi/bi15/parameter.cypher',
     ['fill_KNOWS_windowInteractionSum']),
):
    source = DOCS / 'NeuG/queries/baseline/ldbc-bi' / (query + '.cypher')
    sql, parameter = module.render_query('bi', source, parameters, tpch_params)
    ident = 'bi-' + query.replace('-', '')
    file = OUT.parent / 'queries' / (ident + '.cypher')
    file.write_text(sql + '\n')
    selected.append({'id': ident, 'workload': 'bi', 'query': query,
                     'parameter': parameter, 'sql_path': str(file.relative_to(OUT.parent)),
                     'sql_sha256': hashlib.sha256(file.read_bytes()).hexdigest(),
                     'index_setup': index_path, 'expected_indexes': expected,
                     **({'allow_pattern_agg_variables': True} if ident == 'bi-bi15' else {})})
selected.sort(key=lambda case: (case['workload'], case['query']))
for case in selected:
    directory = module.QUERY_DIRS[case['workload']]
    source = directory / (case['query'] + '.cypher')
    if case['workload'] == 'lsqb' and case['query'] in {'q3','q6','q7'}:
        source = DOCS / 'NeuG/queries/optimized/lsqb' / (case['query'] + '.cypher')
    case['source_query_path'] = str(source.relative_to(DOCS))
    case['source_query_sha256'] = hashlib.sha256(source.read_bytes()).hexdigest()
    if case.get('baseline_sql_path'):
        baseline_source = directory / (case['query'] + '.cypher')
        case['baseline_source_query_path'] = str(baseline_source.relative_to(DOCS))
        case['baseline_source_query_sha256'] = hashlib.sha256(baseline_source.read_bytes()).hexdigest()
    index = DOCS / case['index_setup']
    case['index_setup_sha256'] = hashlib.sha256(index.read_bytes()).hexdigest()
manifest['cases'] = selected
OUT.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + '\n')
from collections import Counter
print('selected', len(selected), dict(Counter(c['workload'] for c in selected)))
