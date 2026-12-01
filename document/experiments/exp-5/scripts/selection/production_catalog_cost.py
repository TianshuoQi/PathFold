"""Price parameter-free complete COUNT queries through the real FILL catalog.

Only original queries and registered index definitions reach the compiler.
Generated explicit queries identify finite alternatives, never supply their
cost. Bound source expansion independently verifies each chosen production plan.
"""
import copy
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import subprocess

from .check_automatic_rewrites import candidate_catalog
from .count_graph_semantics import build_count_catalog, exact_graph_isomorphism
from .select import digest, save
from .verify_bound_count_semantics import Verifier, original_scope_graph, statement_state, verify_query
from myscripts.enumerate_bi_history import read_json
from myscripts.index_execution_work_model import validated_work


VERSION = 'production-original-count-catalog-cost-v2-degree-statistics'


def with_observed_degree_statistics(hypothetical, observed, *, base_reference=None):
    """Attach a new source synopsis without altering frozen virtual row counts."""
    degree = observed.get('degree_statistics')
    if not isinstance(degree, dict) or degree.get('version') != 1 or degree.get('scope') != 'visible_typed_directed_endpoint_degrees':
        raise ValueError('Fresh source statistics need the typed endpoint degree synopsis version 1')
    def counts(stats):
        vertices = {v['type_name']: v['count'] for v in stats['vertex_type_statistics']}
        edges = {(e['type_name'], p['source_vertex'], p['destination_vertex']): p['count']
                 for e in stats['edge_type_statistics'] for p in e['vertex_type_pair_statistics']}
        return vertices, edges
    old_vertices, old_edges = counts(hypothetical)
    vertices, edges = counts(observed)
    if base_reference is not None and (vertices, edges) != counts(base_reference):
        raise ValueError('Observed base relation set or cardinalities differ from the frozen source statistics')
    if vertices != old_vertices or any(old_edges.get(key) != count for key, count in edges.items()):
        raise ValueError('Source degree synopsis and frozen candidate catalog describe different graph counts')
    for endpoint in degree.get('endpoints', []):
        key = (endpoint['relationship'], endpoint['source_vertex'], endpoint['destination_vertex'])
        direction = endpoint['direction']
        node = endpoint['source_vertex'] if direction == 'OUT' else endpoint['destination_vertex']
        if direction not in ('OUT', 'IN') or endpoint['edge_count'] != edges.get(key) or endpoint['vertex_count'] != vertices.get(node):
            raise ValueError('Degree endpoint statistics lack matching observed base counts')
    result = copy.deepcopy(hypothetical)
    result['degree_statistics'] = copy.deepcopy(degree)
    result['degree_statistics_provenance'] = {'source_statistics_sha256': digest(observed),
        'hypothetical_cardinalities_changed': False, 'query_latencies_used': False}
    return result


def schedule(enumeration, prepared):
    queries = {q['id']: q for q in enumeration['input']['queries']}
    if len(queries) != len(enumeration['input']['queries']) or any(q.get('parameter_types') for q in queries.values()):
        raise ValueError('Production catalog costs require unique parameter-free complete queries')
    contexts = {'baseline:' + qid: ((), qid) for qid in queries}
    for job in prepared['jobs']:
        record = prepared['job_records'][job['id']]
        if record['owner'] not in queries or job.get('parameter_types'):
            raise ValueError('Production catalog cost job lacks a complete parameter-free owner')
        contexts[job['id']] = (tuple(sorted(set(record['requires']))), record['owner'])
    for plan in prepared['pending_plans']:
        components = plan['evidence']['components']
        if (len(components) != 1 or components[0].get('owner') != plan['query_id']
                or plan.get('cost_scope') not in ('whole_query', 'whole_query_pipeline')
                or contexts.get(components[0].get('job_id')) !=
                   (tuple(sorted(set(plan['requires']))), plan['query_id'])):
            raise ValueError('Production catalog pricing requires one complete component with the exact required index set')
    groups = defaultdict(set)
    for selected, qid in contexts.values():
        groups[selected].add(qid)
    return queries, contexts, groups


def price(enumeration, prepared, builds, base_schema, schema_path, statistics_path,
          probe, folder, guard, *, workers=4, timeout=180):
    """Return metadata-estimator-compatible records with actual production costs."""
    statistics = read_json(Path(statistics_path))
    model_version = statistics.get('selection_statistics', {}).get('cost_model_version', 'execution-work-v2')
    queries, contexts, groups = schedule(enumeration, prepared)
    definitions = {}
    for candidate in enumeration['candidates']:
        cid = candidate['id']
        _, definition = candidate_catalog(base_schema, candidate, builds[cid])
        definitions[cid] = {**definition, 'id': cid}
    verifier = Verifier(build_count_catalog(enumeration, builds), base_schema)
    original_graphs = {qid: verifier.canonical_graph(original_scope_graph(enumeration, qid)) for qid in queries}
    env = {**os.environ, 'NEUG_DISABLE_INDEX_REWRITE': '0'}
    env.pop('NEUG_INDEX_REWRITE_ALLOW_TARGETS', None)
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    guard.verify()

    def compile_catalog(item):
        selected, qids = item
        target = folder / 'catalogs' / digest(selected)[:24]
        target.mkdir(parents=True, exist_ok=True)
        request = {'stats_path': str(Path(statistics_path).resolve()),
            'candidates': [definitions[cid] for cid in selected],
            'queries': [{k: queries[qid][k] for k in ('id', 'cypher', 'parameter_types') if k in queries[qid]}
                        for qid in sorted(qids)]}
        save(target / 'input.json', request)
        output = target / 'result.json'
        output.unlink(missing_ok=True)
        with (target / 'probe.log').open('w') as log:
            subprocess.run([str(probe), '--compile-only', '--schema', str(schema_path),
                '--input', str(target / 'input.json'), '--output', str(output)],
                env=env, check=True, timeout=timeout, stdout=log, stderr=subprocess.STDOUT)
        raw = read_json(output)
        if (raw.get('complete') is not True or raw.get('compile_only') is not True
                or raw.get('opens_database') is not False or raw.get('executes_queries') is not False
                or raw.get('executes_fills') is not False
                or sorted(raw.get('catalog_candidate_ids', [])) != list(selected)
                or sorted(q['id'] for q in raw.get('queries', [])) != sorted(qids)):
            raise ValueError('Incomplete production catalog cost preparation: ' + str(target))
        records, proofs = {}, {}
        for row in raw['queries']:
            qid = row['id']
            current = verifier.canonical_graph(statement_state(row['bound_rewrite_trace']['before'])['graph'])
            if exact_graph_isomorphism(current, original_graphs[qid]) is None:
                raise ValueError('Production bound input differs from the supplied original query')
            proofs[qid] = verify_query(row, verifier)
            cost = validated_work(row.get('execution_cost'), row.get('logical_plan_stage'), model_version)
            baseline = validated_work(row.get('baseline_execution_cost'), row.get('logical_plan_stage'), model_version)
            search = row.get('index_rewrite_search') or {}
            if (not row.get('candidate_ids') and cost != baseline
                    or search.get('compared') and search.get('original_work') != baseline):
                raise ValueError('Unused indexes or production search changed the independent original plan cost: ' + qid)
            records[qid] = {'ok': True, 'execution_cost': row['execution_cost'],
                'logical_plan_stage': row['logical_plan_stage'], 'cardinality': row['cardinality'],
                'columns': row['columns'], 'wire_columns': row['columns'],
                'wire_column_source': 'GResultSchema_alias_contract',
                'baseline_execution_cost': row['baseline_execution_cost'],
                'production_cost_evidence': str(target), 'used_candidates': row['candidate_ids'],
                'semantic_status': proofs[qid]['status'], 'index_rewrite_search': search}
        save(target / 'semantic-proof.json', {'queries': proofs})
        return selected, records

    observed = {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for selected, records in pool.map(compile_catalog, groups.items()):
            observed.update({(selected, qid): row for qid, row in records.items()})
    for (selected, qid), row in observed.items():
        if row['baseline_execution_cost'] != observed[((), qid)]['execution_cost']:
            raise ValueError('Production catalog changed the independent baseline execution cost')
    statistics = read_json(Path(statistics_path))
    statistics.setdefault('selection_statistics', {}).setdefault('cost_model_version', 'execution-work-v2')
    result = {'complete': True, 'executes_queries': False, 'executes_fills': False,
        'opens_database': False, 'statistics': statistics, 'cost_unit': 'estimated_execution_work',
        'queries': [{'id': identifier, **copy.deepcopy(observed[context])} for identifier, context in contexts.items()],
        'production_cost_provenance': {'version': VERSION, 'input_to_production': 'original_query_and_required_index_catalog_only',
            'catalog_count': len(groups), 'query_catalog_count': len(observed),
            'semantic_proofs_passed': len(observed), 'runtime_measurements_used_for_selection': False,
            'selected_superset_alignment': 'must_be_checked_after_selection'}}
    save(folder / 'metadata-output.json', result)
    save(folder / 'metadata-input.json', {'version': VERSION, 'contexts': {
        jid: {'requires': list(selected), 'query_id': qid} for jid, (selected, qid) in contexts.items()},
        'schema': str(schema_path), 'stats_path': str(statistics_path), 'probe': str(probe)})
    guard.verify(full=True)
    return result
