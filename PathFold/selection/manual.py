"""Prepare the original Hetionet manual candidate pool for budgeted selection.

Only metadata planning is performed. Physical sizes come from the archived
manual build; query latency samples are never read to construct the problem.
"""
import argparse
import copy
from fractions import Fraction as F
from pathlib import Path
import re
import subprocess

from myscripts.benchmark_hetionet_manual import manual_inputs
from myscripts.estimate_bi_index_costs import Statistics, estimate_plan, UNIT
from myscripts.measure_index_runtime import EngineGuard
from .history import read, save, sha


def path_signature(text, anchor):
    """Recognize a two-edge, undirected, endpoint-keyed COUNT(*) path only."""
    text = text.replace('`', '')
    parts = re.split(r'\bRETURN\b', text, flags=re.I)
    if len(parts) != 2:
        return None
    node = r'\(\w+:\w+\)'
    edge = r'-\[(?:\w+)?:\w+\]-'
    paths = re.split(r'\bMATCH\b', parts[0], flags=re.I)
    if paths[0].strip() or any(not re.fullmatch(node + '(?:' + edge + node + ')+', p.strip())
                               for p in paths[1:]):
        return None
    declarations = re.findall(r'\((\w+):(\w+)\)', parts[0])
    labels = dict(declarations)
    if len(labels) != 3 or any(labels[n] != label for n, label in declarations):
        return None
    adjacency = {n: [] for n in labels}
    for match in re.finditer(r'(?=\((\w+):\w+\)-\[(?:\w+)?:([\w]+)\]-\((\w+):\w+\))', parts[0]):
        a, relation, b = match.groups()
        adjacency[a].append((relation, b))
        adjacency[b].append((relation, a))
    if anchor not in adjacency or len(adjacency[anchor]) != 1 or sum(map(len, adjacency.values())) != 4:
        return None
    previous, current, result = None, anchor, [labels[anchor]]
    for _ in range(2):
        choices = [(r, n) for r, n in adjacency[current] if n != previous]
        if len(choices) != 1:
            return None
        relation, following = choices[0]
        result.extend([relation, labels[following]])
        previous, current = current, following
    return tuple(result)


def manual_definition(build):
    commands = build['commands']
    if len(commands) != 2:
        raise ValueError('Expected one manual INT64 column and one COUNT(*) FILL')
    ddl = re.fullmatch(r'ALTER TABLE (\w+) ADD IF NOT EXISTS (\w+) INT64 DEFAULT 0', commands[0])
    fill = re.fullmatch(r'FILL (\w+)\((\w+)\) FROM \(\s*(MATCH[\s\S]+)\s*\)', commands[1])
    if not ddl or not fill or ddl.groups() != fill.groups()[:2]:
        raise ValueError('Unsupported manual layout; do not substitute automatic storage')
    label, prop = ddl.groups()
    source = fill.group(3).strip()
    returned = re.search(r'RETURN\s+(\w+)\.id,\s*count\(\*\) AS (\w+)\s*$', source, re.I)
    if not returned or returned.group(2) != prop:
        raise ValueError('Manual FILL must preserve endpoint counts')
    signature = path_signature(source, returned.group(1))
    if signature is None or signature[0] != label:
        raise ValueError('Unsupported manual path definition')
    return {'signature': signature, 'source_query': source, 'keys': [returned.group(1)],
            'label': label, 'property': prop}


def audit_manual_coverage(inputs, enumeration, prepared):
    """Prove the supplied manual reads cover all available manual-only plans.

    Reuse the original columns wherever the enumerator proves their use. This
    adapter supports endpoint-count prefixes and rejects unsupported new forms.
    """
    definitions = {cid: manual_definition(b) for cid, b in inputs['builds'].items()}
    signatures = {d['signature']: cid for cid, d in definitions.items()}
    if len(signatures) != len(definitions):
        raise ValueError('Duplicate manual logical definitions need an explicit physical-choice model')
    mapping = {}
    for candidate in enumeration['candidates']:
        if candidate['kind'] != 1 or len(candidate['keys']) != 1 or candidate.get('predicates'):
            continue
        if len(candidate['columns']) != 1 or candidate['columns'][0].get('distinct'):
            continue
        if not re.search(r'COUNT\(\*\) AS value_0\s*$', candidate['source_query'], re.I):
            continue
        signature = path_signature(candidate['source_query'], candidate['keys'][0])
        if signature in signatures:
            mapping[candidate['id']] = signatures[signature]
    if set(mapping.values()) != set(definitions) or len(mapping) != len(definitions):
        raise ValueError('Manual definitions do not map bijectively to the enumerated logical definitions')
    queries = {q['shared_query_id']: q for q in enumeration['input']['queries']}
    uses = {sid: [] for sid in queries}
    expanded = copy.deepcopy(inputs)
    expanded_queries = {q['id']: q for q in expanded['queries']}
    newly_reused = []
    for plan in prepared['pending_plans']:
        if plan['requires'] and set(plan['requires']) <= mapping.keys():
            sid = plan['query_id']
            required = sorted(mapping[cid] for cid in plan['requires'])
            row = expanded_queries[queries[sid]['id']]
            if len(required) != 1 or uses[sid]:
                raise ValueError('Extend manual read adapter for this combination: ' + plan['id'])
            definition = definitions[required[0]]
            matches = [line.strip() for line in row['baseline'].splitlines()
                       if line.strip().startswith('MATCH ')]
            if len(matches) < 3:
                raise ValueError('Expected a proper two-edge prefix')
            anchor = re.search(r'\((\w+):\w+\)\s*$', matches[1]).group(1)
            prefix = '\n'.join(matches[:2]) + '\nRETURN ' + anchor + '.id, count(*) AS value'
            # Baselines repeat some node bindings without their already declared labels.
            labels = dict(re.findall(r'\((\w+):(\w+)\)', row['baseline']))
            prefix = re.sub(r'\((\w+)\)', lambda m: '(' + m[1] + ':' + labels[m[1]] + ')', prefix)
            if path_signature(prefix, anchor) != definition['signature']:
                raise ValueError('Enumerator use is not the proved manual prefix: ' + plan['id'])
            remaining = '\n'.join(matches[2:])
            remaining = re.sub(r'\(' + re.escape(anchor) + r'\)',
                '(' + anchor + ':' + definition['label'] + ')', remaining, count=1)
            total = 'SUM(' + anchor + '.' + definition['property'] + ')'
            explicit = remaining + '\nRETURN CASE WHEN ' + total + ' IS NULL THEN 0 ELSE ' + total + ' END AS count'
            if row['requires'] and (row['requires'] != required or row['explicit'] != explicit):
                raise ValueError('Archived explicit read disagrees with the derived prefix read')
            if not row['requires']:
                newly_reused.append({'query': row['name'], 'requires': required, 'automatic_plan': plan['id']})
            row['requires'], row['explicit'] = required, explicit
            uses[sid].append(plan['id'])
    for sid, query in queries.items():
        expected = bool(expanded_queries[query['id']]['requires'])
        if len(uses[sid]) != int(expected):
            raise ValueError('Manual query alternatives changed; extend the read adapter: ' + sid)
    expanded['policy'] = 'Manual candidate pool with all supplied manual-only reads, selected independently at each budget'
    return expanded, definitions, {'status': 'all_supplied_manual_only_rewrites_covered',
        'automatic_to_manual': mapping, 'query_rewrite_coverage': uses,
        'manual_candidates': len(definitions), 'manual_rewrites': sum(map(len, uses.values())),
        'additional_cross_query_reuse': newly_reused,
        'scope': 'All manual-only rewrites in the supplied full automatic plan enumeration; not unenumerated legal plans',
        'physical_layout': 'Original manual INT64 DEFAULT 0 counts; automatic presence fields and sizes are not reused'}


def make_problem(automatic, enumeration, inputs, storage, estimates):
    queries = {q['shared_query_id']: q for q in enumeration['input']['queries']}
    manual = {q['id']: q for q in inputs['queries']}
    if set(queries) != {q['id'] for q in automatic['queries']}:
        raise ValueError('Automatic and manual query universes differ')
    if set(storage) != set(inputs['builds']):
        raise ValueError('Incomplete original manual storage measurements')
    problem = {'mode': 'plans', 'candidate_pool': 'manual', 'budget_bytes': automatic['budget_bytes'],
        'cost_unit': UNIT, 'candidates': [{'id': cid, 'size_bytes': storage[cid]['value'],
            'build_cost': 0, 'maintenance_cost': 0} for cid in sorted(inputs['builds'])],
        'queries': [], 'conflicts': [], 'execution_policy': copy.deepcopy(automatic['execution_policy']),
        'plan_generation': {'complete': True, 'truncated': False,
            'scope': 'All supplied manual-only rewrites, checked against full automatic enumeration'}}
    if automatic.get('cost_unit') != UNIT:
        raise ValueError('Automatic and manual costs must use the same estimator unit')
    for original in automatic['queries']:
        sid = original['id']; query = queries[sid]; row = manual[query['id']]
        if row['baseline'] != query['cypher']:
            raise ValueError('Different baseline query text')
        if F(estimates['baseline:' + query['id']]['work']) != F(original['baseline_cost']):
            raise ValueError('Manual and automatic baseline estimates differ: ' + sid)
        plans = []
        if row['requires']:
            plans.append({'id': 'manual-read:' + sid, 'requires': row['requires'],
                'explicit_views': row['requires'], 'read_use_count': 1,
                'cost': estimates['manual:' + query['id']]['work']})
        problem['queries'].append({'id': sid, 'frequency': original['frequency'],
            'baseline_cost': original['baseline_cost'], 'plans': plans})
    return problem


def prepare(source, automatic_problem, output, probe):
    source, output, probe = Path(source).resolve(), Path(output).resolve(), Path(probe).resolve()
    source_files = ['manual/frozen-inputs.json', 'manual/build-state.json',
        'manual/native-storage-progress.json', 'training-full/execution-enumeration.json',
        'training-full/prepared.json']
    hashes = {rel: sha(source / rel) for rel in source_files}
    inputs = read(source / 'manual/frozen-inputs.json')
    enumeration = read(source / 'training-full/execution-enumeration.json')
    prepared = read(source / 'training-full/prepared.json')
    # Revalidate original files and the exact prefix-to-SUM transformation.
    if manual_inputs(Path(inputs['source_root']), enumeration) != inputs:
        raise ValueError('Archived manual definitions or query texts changed')
    inputs, definitions, coverage = audit_manual_coverage(inputs, enumeration, prepared)
    storage = read(source / 'manual/native-storage-progress.json')
    state = read(source / 'manual/build-state.json')
    if storage != state['storage'] or sum(s['value'] for s in storage.values()) != state['storage_bytes']:
        raise ValueError('Manual storage provenance mismatch')
    original = read(automatic_problem)
    history_path = Path(automatic_problem).resolve().parent.parent / 'history.json'
    counts = None
    if history_path.is_file():
        counts = {}
        for row in read(history_path)['history']:
            counts[row['query_id']] = counts.get(row['query_id'], 0) + row['count']
        if set(counts) != {q['name'] for q in inputs['queries']}:
            raise ValueError('History does not cover the exact manual workload')
    session = {'source_root': str(source), 'source_hashes': hashes,
        'automatic_problem_sha256': sha(automatic_problem), 'adapter_sha256': sha(Path(__file__)),
        'history_sha256': sha(history_path) if counts is not None else None}
    output.mkdir(parents=True, exist_ok=True)
    if (output / 'session.json').exists() and read(output / 'session.json') != session:
        raise ValueError('Manual preparation inputs changed; use a fresh output directory')
    save(output / 'session.json', session)
    save(output / 'coverage.json', coverage)
    save(output / 'frozen-inputs.json', inputs)
    jobs = [{'id': 'baseline:' + q['id'], 'cypher': q['baseline']} for q in inputs['queries']]
    jobs += [{'id': 'manual:' + q['id'], 'cypher': q['explicit']} for q in inputs['queries'] if q['requires']]
    folder = output / 'estimated'; folder.mkdir(exist_ok=True)
    guard = EngineGuard(probe)
    request = {'database_path': str(source / 'manual/sandbox-db'), 'queries': jobs,
        'schema_output': str(folder / 'catalog-schema.yaml'), 'stats_output': str(folder / 'catalog-statistics.json')}
    save(folder / 'planner-input.json', request)
    with (folder / 'planner.log').open('w') as log:
        subprocess.run([str(probe), str(folder / 'planner-input.json'), str(folder / 'planner-output.json')],
                       stdout=log, stderr=subprocess.STDOUT, check=True, timeout=1800)
    guard.verify(full=True)
    raw = read(folder / 'planner-output.json')
    records = {q['id']: q for q in raw['queries']}
    if not raw['complete'] or set(records) != {j['id'] for j in jobs}:
        raise ValueError('Incomplete metadata planning of manual query alternatives')
    stats = Statistics(raw['statistics'])
    costs = {j['id']: estimate_plan(records[j['id']], j['cypher'], stats) for j in jobs}
    problem = make_problem(original, enumeration, inputs, storage, costs)
    save(folder / 'cost-estimates.json', costs)
    save(folder / 'problem.json', problem)
    exported = {'input': copy.deepcopy(enumeration['input']), 'candidates': [
        {'id': cid, **d, 'definition_key': 'manual:' + cid} for cid, d in definitions.items()]}
    frequencies = {q['id']: q['frequency'] for q in problem['queries']}
    for query in exported['input']['queries']:
        weight = counts[query['template_id']] if counts is not None else frequencies[query['shared_query_id']]
        if counts is not None and F(weight, sum(counts.values())) != F(frequencies[query['shared_query_id']]):
            raise ValueError('History counts and selection frequencies differ')
        query['executions'] = [{'count': weight, 'parameters': {}}]
    pending = []
    for query in enumeration['input']['queries']:
        row = next(q for q in inputs['queries'] if q['id'] == query['id'])
        if row['requires']:
            pending.append({'id': 'manual-read:' + query['shared_query_id'],
                'query_id': query['shared_query_id'], 'requires': row['requires'],
                'evidence': {'components': [{'job_id': 'manual:' + query['id']}]}})
    save(output / 'execution-enumeration.json', exported)
    save(output / 'prepared.json', {'jobs': jobs, 'pending_plans': pending})
    save(output / 'native-builds.json', inputs['builds'])
    if any(sha(source / rel) != digest for rel, digest in hashes.items()):
        raise ValueError('Source inputs changed during preparation')
    save(folder / 'model-provenance.json', {'cost_unit': UNIT,
        'model': 'Same logical row-work estimator as automatic selection, original manual explicit reads',
        'baseline_costs_equal_automatic': True, 'frequencies_equal_automatic': True,
        'runtime_measurements_used_for_selection': False, 'database_query_executions': 0,
        'storage': 'Original manual per-index measured allocated bytes; no automatic-size substitution',
        'manual_candidates': len(definitions), 'manual_rewrites': len(pending),
        'benchmark_weight_unit': 'history execution counts' if counts is not None else 'normalized frequency',
        'planner_engine_digest': guard.digest, 'source_inputs_unchanged': True})
    print(f'Manual pool: {len(definitions)} candidates, {len(pending)} rewrites; metadata planning only', flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, required=True, help='Archived Hetionet full-pool experiment')
    parser.add_argument('--problem', type=Path, required=True, help='Automatic problem supplying baseline and frequencies')
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--probe', type=Path, default=Path('build/examples/cpp/estimate_index_queries'))
    args = parser.parse_args(argv)
    prepare(args.source, args.problem, args.output, args.probe)
