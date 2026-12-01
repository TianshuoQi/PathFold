"""Audit finite selection plans against discovery from original queries only.

This is a compiler audit, not a database experiment. Each distinct required
index set gets an isolated hypothetical catalog. Usage bindings and rendered
queries are inspected only by the independent static check, never sent to the
production discovery probe. Physical read sets cannot prove execution
equivalence, particular application identities, or repeated use of one index.
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import time

import yaml

from selection.check_automatic_rewrites import candidate_catalog, _physical_key
from myscripts.index_rewrite_catalog_guard import ensure_catalog_isolation


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def write_json(path, value):
    path = Path(path)
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(json.dumps(value, indent=2, ensure_ascii=False) + '\n')
    temporary.replace(path)


def load(path):
    return json.loads(Path(path).read_text())


def signature(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def count_star(expression):
    return (expression.get('kind') == 5 and expression.get('name') == 'COUNT'
            and expression.get('children') == [] and not expression.get('distinct')
            and expression.get('type') == 'INT64')


def check_combination(plan, enumeration):
    """Independent nonoverlap/boundary proof for closed bag COUNT queries.

The proof assumes each enumerated candidate's checked source contract. It
does not independently prove the materialization, nor evaluate graph data.
Unsupported shapes remain unproved, not invalid or silently skipped.
"""
    unsupported, invalid, applications = [], [], []
    candidates = {item['id']: item for item in enumeration['candidates']}
    indices = plan.get('evidence', {}).get('use_indices', [])
    if plan.get('semantic_check') != 'passed' or len(indices) != 1:
        return dict(status='unproved', reasons=['Expected one checked local Usage atom'], applications=[])
    try:
        use = enumeration['uses'][indices[0]]
        part = enumeration['query_parts'][use.get('query_part_ref', use['source'])]
        if use['source'].rsplit('/', 2)[0] != plan['query_id']:
            invalid.append('Usage belongs to a different original query')
        expected = set(plan.get('explicit_views', plan['requires']))
        if set(use['candidate_ids']) != expected or not expected.issubset(plan['requires']):
            invalid.append('Plan physical set differs from its Usage reads')
        if len(use['reads']) != len(use['candidate_ids']):
            invalid.append('Missing ordered read application')
        if (use.get('scope') != 'local' or use.get('distinct') or use.get('group_by')
                or part.get('unsupported_reason') or part.get('input_bindings')
                or part.get('distinct') or part.get('group_by')
                or use.get('forbid_edge_reuse') or use.get('edge_identity_predicates')
                or use.get('remaining_filters') or use.get('post_expressions')
                or part.get('predicates') or any(c.get('optional') or c.get('predicates')
                                                  for c in part['clauses'])
                or any(r.get('recursive') or r.get('path_semantics') != 'WALK'
                       for r in part['relationships'])):
            unsupported.append('Outside predicate-free mandatory fixed-hop bag scope')
        if (not part.get('aggregates') or not all(map(count_star, part['aggregates']))
                or not all(map(count_star, part.get('outputs', [])))
                or not use.get('singleton_empty_input')):
            unsupported.append('Output is not a closed global INT64 COUNT(*)')
        nodes = {node['binding']: node for node in part['nodes']}
        relationships = part['relationships']
        covered = set()
        for number, (cid, read) in enumerate(zip(use['candidate_ids'], use['reads'])):
            candidate = candidates[cid]
            evidence = candidate.get('validation', {})
            if (evidence.get('source_binding') != 'passed'
                    or evidence.get('semantic_proof') != 'rule_checked_under_declared_contracts'):
                unsupported.append(f'{cid}: source contract is not checked')
            if (candidate.get('kind') != 1 or candidate.get('predicates')
                    or len(candidate.get('columns', [])) != 1
                    or candidate['columns'][0].get('kind') != 1
                    or candidate['columns'][0].get('distinct')
                    or candidate['columns'][0].get('type') != 'INT64'
                    or candidate['storage'].get('kind') not in ('vertex', 'derived_edge')
                    or not candidate['storage'].get('unique_key')
                    or read.get('optional') or read.get('match_predicates')
                    or read.get('null_bindings') or read.get('no_match_projections')):
                unsupported.append(f'{cid}: not an ordinary complete keyed row count')
            edges = set(read['covered_relationships'])
            if not edges or any(type(i) is not int or i < 0 or i >= len(relationships) for i in edges):
                invalid.append(f'application {number}: empty or unknown source edges')
                continue
            if covered & edges:
                invalid.append(f'application {number}: overlapping original edges {sorted(covered & edges)}')
            covered |= edges
            bindings = read['bindings']
            source_nodes = {node['binding']: node for node in candidate['nodes']}
            inverse = {canonical: original for original, canonical in bindings.items()}
            if not set(source_nodes).issubset(inverse) or not set(candidate['keys']).issubset(inverse):
                invalid.append(f'application {number}: incomplete node/key mapping')
                continue
            bound_nodes = {inverse[name] for name in source_nodes}
            retained = {inverse[name] for name in candidate['keys']}
            hidden = bound_nodes - retained
            for name, source in source_nodes.items():
                original = inverse[name]
                if original not in nodes or nodes[original]['labels'] != source['labels']:
                    invalid.append(f'application {number}: node domain mismatch')
            incident = {part['nodes'][relationships[i][endpoint]]['binding']
                        for i in edges for endpoint in ('source', 'destination')}
            if incident != bound_nodes:
                invalid.append(f'application {number}: covered edges do not bind its complete region')
            outside = {part['nodes'][rel[endpoint]]['binding']
                       for i, rel in enumerate(relationships) if i not in edges
                       for endpoint in ('source', 'destination')}
            if hidden & outside:
                invalid.append(f'application {number}: removes surviving join identities {sorted(hidden & outside)}')
            applications.append(dict(candidate_id=cid, covered_relationships=sorted(edges),
                                     retained_bindings=sorted(retained), hidden_bindings=sorted(hidden),
                                     storage_kind=candidate['storage']['kind']))
        remaining = set(use['remaining_relationships'])
        if remaining & covered or remaining | covered != set(range(len(relationships))):
            invalid.append('Covered and residual edges do not partition the original query')
        if len(use['reads']) != plan.get('read_use_count'):
            invalid.append('Plan read-use count differs from its actual Usage applications')
    except (KeyError, IndexError, TypeError, ValueError) as error:
        unsupported.append('Incomplete proof input: ' + str(error))
    return dict(status='invalid' if invalid else 'unproved' if unsupported else 'proved_under_candidate_contracts',
                reasons=invalid + unsupported, applications=applications,
                proof='Disjoint bag regions; every shared or surviving graph identity is retained; '
                      'keyed complete COUNT(*) values compose by multiplication under the declared candidate contracts',
                validates_materialization=False, validates_production_expression_equivalence=False)


def classify(plan, static, result, query, expected_columns):
    expected = set(plan.get('explicit_views', plan['requires']))
    record = dict(plan_id=plan['id'], query_id=plan['query_id'], requires=sorted(set(plan['requires'])),
                  expected_views=sorted(expected), read_use_count=plan.get('read_use_count'),
                  repeated_physical_application=plan.get('read_use_count', 0) > len(expected),
                  combination_semantics=static, consumed_views=[], missing_views=sorted(expected),
                  output_contract_preserved=False, production_target_set_reached=False,
                  exact_application_plan='unproved', execution_equivalence='not_checked',
                  alternative_equivalence='unproved')
    if static['status'] == 'invalid':
        record['classification'] = 'invalid_combination'
        return record
    if result.get('error'):
        record.update(classification='probe_unproved', error=result['error'])
        return record
    safety = {'compile_only': True, 'executes_queries': False, 'executes_fills': False,
              'opens_database': False, 'contract_source': 'GResultSchema_alias_contract',
              'discovery_input': 'original_query_and_registered_fill_catalog'}
    if any(result.get(k) != value for k, value in safety.items()):
        record.update(classification='probe_unproved', error='Missing compiler-only discovery evidence')
        return record
    registrations = {item['id']: item for item in result.get('candidates', [])}
    rows = {item['id']: item for item in result.get('queries', [])}
    row = rows.get(query['id'], {})
    if set(registrations) != set(plan['requires']):
        record.update(classification='probe_unproved', error='Catalog set differs from exact required set')
        return record
    failed = [cid for cid, item in registrations.items() if item.get('registered') is not True]
    if failed:
        record.update(classification='registration_unproved', failed_registrations=failed,
                      errors={cid: registrations[cid].get('error') for cid in failed})
        return record
    if not row.get('planned'):
        record.update(classification='production_planning_failure', failure_stage=row.get('failure_stage'),
                      error=row.get('error', 'Original query was not planned'))
        return record
    try:
        introduced = {_physical_key(read) for read in row.get('introduced_reads', [])}
        consumed = {cid for cid, item in registrations.items()
                    if {_physical_key(read) for read in item.get('physical_reads', [])} & introduced}
    except ValueError as error:
        record.update(classification='probe_unproved', error=str(error))
        return record
    record.update(consumed_views=sorted(consumed), missing_views=sorted(expected - consumed),
                  logical_plan=row.get('logical_plan'),
                  output_contract_preserved=(row.get('output_contract_preserved') is True
                      and row.get('columns') == row.get('baseline_columns') == expected_columns))
    if not record['output_contract_preserved']:
        record['classification'] = 'output_contract_failure'
    elif static['status'] != 'proved_under_candidate_contracts':
        record['classification'] = 'combination_semantics_unproved'
    elif expected.issubset(consumed):
        record.update(classification='required_physical_read_set_witness', production_target_set_reached=True)
    else:
        record['classification'] = 'production_combination_not_realized'
        record['limitation'] = ('Production did not consume every requested physical target. '
                                'This does not prove that every alternative implicit plan is impossible or inequivalent.')
    return record


def probe_catalog(folder, identifiers, query_ids, candidates, builds, queries, schema, binary, env, timeout):
    folder.mkdir(parents=True, exist_ok=True)
    try:
        current = schema
        definitions = []
        for cid in identifiers:
            current, definition = candidate_catalog(current, candidates[cid], builds[cid])
            definition['id'] = cid
            definitions.append(definition)
        originals = [{key: queries[qid][key] for key in ('id', 'cypher', 'parameter_types') if key in queries[qid]}
                     for qid in sorted(query_ids)]
        for query in originals:
            ensure_catalog_isolation(query['cypher'])
        request = dict(candidates=definitions, queries=originals)
        input_path, schema_path, output_path = folder / 'input.json', folder / 'schema.yaml', folder / 'result.json'
        identity = signature(dict(request=request, schema=current))
        checkpoint = folder / 'completed.json'
        if checkpoint.exists():
            saved = load(checkpoint)
            if (saved.get('request_sha256') != identity or saved.get('result_sha256') != digest(output_path)
                    or saved.get('input_sha256') != digest(input_path)
                    or saved.get('schema_sha256') != digest(schema_path)):
                raise ValueError('Resume artifact does not match the original query and exact index set')
            return load(output_path)
        write_json(input_path, request)
        schema_path.write_text(yaml.safe_dump(current, sort_keys=False))
        command = [str(binary), '--compile-only', '--schema', str(schema_path),
                   '--input', str(input_path), '--output', str(output_path)]
        with (folder / 'probe.log').open('w') as log:
            process = subprocess.run(command, env=env, stdout=log, stderr=subprocess.STDOUT, timeout=timeout)
        if process.returncode or not output_path.exists():
            raise RuntimeError(f'Probe exited {process.returncode}; inspect {folder / "probe.log"}')
        result = load(output_path)
        write_json(checkpoint, dict(request_sha256=identity, result_sha256=digest(output_path),
                                   input_sha256=digest(input_path), schema_sha256=digest(schema_path)))
        return result
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, KeyError) as error:
        result = dict(error=str(error))
        write_json(folder / 'failure.json', result)
        return result


def run(campaign, output, binary, library_directory, *, workers=2, timeout=60, max_catalogs=None):
    campaign, output, binary = map(lambda p: Path(p).resolve(), (campaign, output, binary))
    library_directory = Path(library_directory).resolve()
    inputs = {key: campaign / path for key, path in dict(
        prepared='plans/prepared.json', enumeration='plans/native-enumeration.json',
        builds='plans/native-builds.json', problem='estimated/problem.json', schema='prepare/schema.yaml').items()}
    env = dict(os.environ, LD_LIBRARY_PATH=str(library_directory), NEUG_DISABLE_INDEX_REWRITE='0')
    env.pop('NEUG_INDEX_REWRITE_ALLOW_TARGETS', None)
    linked = subprocess.run(['ldd', str(binary)], env=env, text=True, capture_output=True, check=True, timeout=10)
    matches = re.findall(r'libneug\.so\s+=>\s+(\S+)', linked.stdout)
    if len(matches) != 1 or Path(matches[0]).resolve() != library_directory / 'libneug.so':
        raise ValueError('The production discovery library is not the requested frozen snapshot')
    manifest = dict(input_sha256={str(path): digest(path) for path in inputs.values()},
                    probe=str(binary), probe_sha256=digest(binary), library=str(library_directory / 'libneug.so'),
                    library_sha256=digest(library_directory / 'libneug.so'),
                    implementation_sha256={str(path): digest(path) for path in
                        (Path(__file__).resolve(), Path(__file__).with_name('check_automatic_rewrites.py').resolve())},
                    max_catalogs=max_catalogs, production_environment={key: env.get(key) for key in
                        ('LD_LIBRARY_PATH', 'NEUG_DISABLE_INDEX_REWRITE', 'NEUG_INDEX_REWRITE_ALLOW_TARGETS')})
    output.mkdir(parents=True, exist_ok=True)
    if (output / 'manifest.json').exists() and load(output / 'manifest.json') != manifest:
        raise ValueError('Audit resume would mix engines, inputs, or implementations; use a fresh output directory')
    write_json(output / 'manifest.json', manifest)
    prepared, enumeration, builds, problem = (load(inputs[key]) for key in ('prepared', 'enumeration', 'builds', 'problem'))
    schema = yaml.safe_load(inputs['schema'].read_text())
    candidates = {item['id']: item for item in enumeration['candidates']}
    queries = {item['id']: item for item in enumeration['input']['queries']}
    supplied = {item['id']: item for item in prepared['pending_plans']}
    plans = []
    for query in problem['queries']:
        for item in query['plans']:
            plan = supplied[item['id']]
            if plan['query_id'] != query['id'] or set(item['requires']) != set(plan['requires']):
                raise ValueError('Finite selection model differs from the prepared plan')
            plans.append(plan)
    if len(plans) != len(supplied) or len({item['id'] for item in plans}) != len(plans):
        raise ValueError('Prepared and finite-model plan denominators differ')
    static = {plan['id']: check_combination(plan, enumeration) for plan in plans}
    groups = defaultdict(set)
    for plan in plans:
        groups[tuple(sorted(set(plan['requires'])))].add(plan['query_id'])
    ordered = sorted(groups, key=lambda ids: (-len(ids), ids))
    selected = ordered if max_catalogs is None else ordered[:max_catalogs]
    group_ids = {ids: signature(ids)[:20] for ids in ordered}
    write_json(output / 'schedule.json', dict(plan_count=len(plans), catalog_count=len(groups),
        query_catalog_count=sum(map(len, groups.values())),
        static_status_counts=dict(Counter(item['status'] for item in static.values())),
        selected_catalog_count=len(selected), plans=plans, static_checks=static))
    results = {}
    started = time.monotonic()
    with ThreadPoolExecutor(max_workers=workers) as executor:
        pending = {executor.submit(probe_catalog, output / 'catalogs' / group_ids[ids], ids, groups[ids],
            candidates, builds, queries, schema, binary, env, timeout): ids for ids in selected}
        for future in as_completed(pending):
            ids = pending[future]
            results[ids] = future.result()
            if len(results) <= 3 or len(results) % 25 == 0:
                print(json.dumps(dict(completed_catalogs=len(results), total_catalogs=len(selected),
                                      elapsed_seconds=round(time.monotonic() - started, 2))), flush=True)
            if len(results) % 25 == 0:
                write_json(output / 'progress.json', dict(completed_catalogs=len(results),
                    total_catalogs=len(selected), elapsed_seconds=time.monotonic() - started))
    records = []
    for plan in plans:
        ids = tuple(sorted(set(plan['requires'])))
        result = results.get(ids, dict(error='Explicit catalog limit: not attempted'))
        columns = prepared['baseline_plans']['baseline:' + plan['query_id']]['columns']
        row = classify(plan, static[plan['id']], result, queries[plan['query_id']], columns)
        row['artifacts'] = str(output / 'catalogs' / group_ids[ids])
        row['query_names'] = queries[plan['query_id']].get('names', [])
        records.append(row)
    # Fail closed if a concurrent build or an input edit invalidated the audit.
    if any(digest(path) != expected for path, expected in manifest['input_sha256'].items()) or \
            digest(binary) != manifest['probe_sha256'] or \
            digest(library_directory / 'libneug.so') != manifest['library_sha256']:
        raise ValueError('Frozen engine or input changed during the audit')
    combinations = [row for row in records if row.get('read_use_count', 0) > 1]
    report = dict(format_version=1, compile_only=True, executes_queries=False, executes_fills=False,
        opens_database=False, simulated_ready_in_nonpersistent_catalog=True,
        discovery_input='original_query_and_exact_required_index_catalog_only',
        uses_sent_to_production=False, rendered_queries_sent_to_production=False,
        plan_count=len(records), combination_plan_count=len(combinations),
        distinct_catalog_count=len(groups), attempted_catalog_count=len(results),
        attempted_all_catalogs=len(results) == len(groups),
        status_counts=dict(Counter(row['classification'] for row in records)),
        combination_status_counts=dict(Counter(row['classification'] for row in combinations)),
        static_status_counts=dict(Counter(item['status'] for item in static.values())),
        alternative_equivalent_proven_count=0, execution_equivalence_checked=False,
        all_complete_plans_proven=False,
        limitations=['Typed physical reads and output columns are necessary evidence, not an equivalence proof.',
                     'This probe selects one production plan, not every reachable plan or index order.',
                     'Repeated applications and exact original-edge replacement identities remain unproved.',
                     'No alternative path is declared equivalent without an independent proof.',
                     'Static combination proof is conditional on the enumerator-checked candidate contracts.'],
        provenance=manifest, elapsed_seconds=time.monotonic() - started, plans=records)
    write_json(output / 'report.json', report)
    write_json(output / 'failures.json', [row for row in records if row['classification'] != 'required_physical_read_set_witness'])
    print(json.dumps({key: report[key] for key in ('plan_count', 'combination_plan_count', 'status_counts',
                                                  'combination_status_counts', 'elapsed_seconds')}, indent=2), flush=True)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--campaign', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--probe', required=True, type=Path)
    parser.add_argument('--library-directory', required=True, type=Path)
    parser.add_argument('--workers', type=int, default=2)
    parser.add_argument('--timeout', type=float, default=60)
    parser.add_argument('--max-catalogs', type=int)
    args = parser.parse_args()
    if args.workers < 1 or args.timeout <= 0 or (args.max_catalogs is not None and args.max_catalogs < 0):
        parser.error('workers/timeout must be positive and max-catalogs nonnegative')
    run(args.campaign, args.output, args.probe, args.library_directory,
        workers=args.workers, timeout=args.timeout, max_catalogs=args.max_catalogs)


if __name__ == '__main__':
    main()
