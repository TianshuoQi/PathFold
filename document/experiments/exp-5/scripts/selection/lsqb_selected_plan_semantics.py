"""Independently check selected generated COUNT plans, without rewrite discovery.

This is post-selection validation. It compiles the explicit witnesses in a
schema-only catalog with no registered FILL indexes, captures their bound graph,
and expands their actual materializations against the original query graph.
No resulting price is fed back to the selection model.
"""
import argparse
from collections import Counter
import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess

import yaml

from .count_graph_semantics import CountSourceError, _schema_primary_keys
from .lsqb_count_semantics import NativeVerifier, validate
from .verify_bound_count_semantics import (
    Unproved, require, statement_state, verify_logical, zero,
)


def read(path):
    return json.loads(Path(path).read_text())


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def generated_count_state(statement):
    """Adapt exact generated spellings without weakening the COUNT proof.

    The binder registers both occurrences of SUM in a null-to-zero CASE. They
    may be merged only when both their unique binding and complete expression
    agree. Generated positive-count filters spell ``count > 0`` where the
    implicit rewriter spells ``count <> 0``. These agree for checked COUNT
    materializations with representable INT64 values; the verifier still has
    to prove that every normalized filter is a factor of that exact kind.
    """
    normalized = copy.deepcopy(statement)
    changes = []
    for single in normalized.get('single_queries', []):
        for part in single.get('parts', []):
            projection = part.get('projection') or {}
            unique = {}
            for expression in projection.get('aggregates', []):
                uid = expression.get('uid')
                require(uid, 'Aggregate registry entry has no unique binding')
                if uid in unique:
                    require(unique[uid] == expression,
                            'Same aggregate binding has different registered expressions')
                    changes.append(dict(rule='same_bound_aggregate_registration', uid=uid))
                else:
                    unique[uid] = expression
            projection['aggregates'] = list(unique.values())

            def normalize_predicate(expression):
                if not expression:
                    return
                if expression.get('kind') == 'AND' or expression.get('function') == 'AND':
                    for child in expression.get('children', []):
                        normalize_predicate(child)
                elif (expression.get('kind') == 'GREATER_THAN' and
                      expression.get('function') == 'GREATER_THAN'):
                    children = expression.get('children', [])
                    require(len(children) == 2 and children[0].get('kind') == 'PROPERTY'
                            and children[0].get('type') == 'INT64' and zero(children[1]),
                            'Positive filter is not a count property > 0')
                    expression['kind'] = expression['function'] = 'NOT_EQUALS'
                    changes.append(dict(rule='nonnegative_count_positive_equals_nonzero',
                        owner_uid=children[0].get('owner_uid'), property=children[0].get('property')))

            for clause in part.get('reading_clauses', []):
                normalize_predicate(clause.get('predicate'))
    return statement_state(normalized), changes


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--engine', type=Path,
                        help='Frozen validation engine when this round has no engine link yet')
    args = parser.parse_args(argv)
    root = args.root.resolve()
    manifest = read(root / 'manifest.json')
    source = Path(manifest['source'])
    completed = read(root / 'selection-complete.json')
    enumeration = read(source / 'plans/native-enumeration.json')
    prepared = read(source / 'plans/prepared.json')
    builds = read(source / 'plans/native-builds.json')
    originals = {q['id']: q for q in enumeration['input']['queries']}
    proposals = {p['id']: p for p in prepared['pending_plans']}
    jobs = {j['id']: j for j in prepared['jobs']}
    witnesses = {}
    decisions = []
    for item in read(completed['summary']):
        path = Path(item['decision']).with_name('selection.json')
        decisions.append(path)
        for choice in read(path)['query_plans']:
            pid = choice['plan']
            if pid not in proposals:
                if choice['cost'] != choice['baseline_cost']:
                    raise ValueError('Unknown non-baseline selected plan: ' + str(pid))
                continue
            proposal = proposals[pid]
            if proposal['query_id'] != choice['query'] or not set(proposal['requires']) <= set(item['selected']):
                raise ValueError('Selected witness has inconsistent owner or requirements')
            if len(proposal['evidence']['components']) != 1:
                raise ValueError('Selected witness is not one complete generated query: ' + pid)
            witnesses[pid] = proposal
    output = root / 'validation/selected-generated-plans'
    output.mkdir(parents=True, exist_ok=True)
    query_jobs = [{'id': 'baseline:' + qid, 'cypher': q['cypher']} for qid, q in sorted(originals.items())]
    query_jobs += [{'id': pid, 'cypher': jobs[p['evidence']['components'][0]['job_id']]['cypher']}
                   for pid, p in sorted(witnesses.items())]
    request = dict(stats_path=str(source / 'catalog/statistics.json'), candidates=[], queries=query_jobs)
    (output / 'input.json').write_text(json.dumps(request, indent=2) + '\n')
    library = (args.engine if args.engine else root / 'engine').resolve()
    require((library / 'check_index_rewrites').is_file() and (library / 'libneug.so').is_file(),
            'Missing frozen validation engine; specify --engine')
    env = {**os.environ, 'LD_LIBRARY_PATH': str(library), 'NEUG_DISABLE_INDEX_REWRITE': '0'}
    env.pop('NEUG_INDEX_REWRITE_ALLOW_TARGETS', None)
    with (output / 'probe.log').open('w') as log:
        subprocess.run([str(library / 'check_index_rewrites'), '--compile-only', '--schema',
            str(source / 'catalog/schema.yaml'), '--input', str(output / 'input.json'),
            '--output', str(output / 'result.json')], env=env, stdout=log, stderr=subprocess.STDOUT,
            timeout=600, check=True)
    raw = read(output / 'result.json')
    if (raw.get('complete') is not True or raw.get('catalog_candidate_ids') != [] or
            any(raw.get(k) is not False for k in ('opens_database', 'executes_queries', 'executes_fills')) or
            [r['id'] for r in raw['queries']] != [q['id'] for q in query_jobs]):
        raise ValueError('Generated witness validation did not remain schema-only')
    records = {r['id']: r for r in raw['queries']}
    for row in raw['queries']:
        trace = row.get('bound_rewrite_trace', {})
        if (not row.get('planned') or not row.get('output_contract_preserved') or
                trace.get('version') != 1 or trace.get('capture_error') or
                trace.get('steps') or trace.get('before') != trace.get('after')):
            raise ValueError('Explicit validation has no unchanged, complete bound input: ' + row['id'])
    if any(r['index_rewrite_search']['compared'] or r['index_rewrite_search']['alternatives']
           for r in raw['queries']):
        raise ValueError('Explicit witness validation unexpectedly searched index rewrites')
    schema = yaml.safe_load((source / 'prepare/schema.yaml').read_text())
    definitions, excluded = {}, {}
    keys = _schema_primary_keys(enumeration)
    for candidate in enumeration['candidates']:
        cid = candidate['id']
        try:
            definitions[cid] = validate(candidate, builds[cid], keys, schema)
        except CountSourceError as error:
            excluded[cid] = str(error)
    verifier = NativeVerifier(definitions, schema)
    rows = []
    for pid, proposal in sorted(witnesses.items()):
        qid = proposal['query_id']
        row, original = records[pid], records['baseline:' + qid]
        proof = dict(status='outside_finite_COUNT_scope', query_id=qid, plan_id=pid,
                     requires=proposal['requires'])
        if row['columns'] != original['columns']:
            raise ValueError('Generated witness output contract differs: ' + pid)
        if qid in {'q1', 'q2', 'q3'}:
            try:
                state, normalizations = generated_count_state(row['bound_rewrite_trace']['before'])
                base = statement_state(original['bound_rewrite_trace']['before'])
                require(base['aggregate']['kind'] == 'count' and not base['predicates'],
                        'Original is outside predicate-free global COUNT scope')
                expanded = verifier.prove_state(state, verifier.canonical_graph(base['graph']))
                used = set(expanded['factor_counts']) | {r['candidate_id'] for r in
                    expanded['bag_expansions'] + expanded['boolean_presence_expansions']}
                if not used <= set(proposal['requires']):
                    raise Unproved('Generated plan reads an undeclared carrier')
                proof.update(status='bound_semantics_proved', expansion=expanded,
                    checked_normalizations=normalizations,
                    arithmetic_scope='nonnegative counts with representable INT64 intermediates',
                    materialization_scope='complete actual FILL definitions and current maintained contents')
                try:
                    physical = verify_logical(row['structured_logical_plan'], state, verifier)
                except Unproved as error:
                    physical = dict(status='not_proved', reason=str(error))
                proof['physical_plan'] = physical
            except (Unproved, KeyError, TypeError, IndexError) as error:
                proof.update(status='not_proved', reason=str(error))
        path = output / (pid + '.json')
        path.write_text(json.dumps(proof, indent=2) + '\n')
        rows.append(dict(query_id=qid, plan_id=pid, status=proof['status'], proof=path.name,
                         proof_sha256=sha(path), reason=proof.get('reason')))
    passed = all(r['status'] == 'bound_semantics_proved' for r in rows if r['query_id'] in {'q1', 'q2', 'q3'})
    inputs = [source / 'plans/native-enumeration.json', source / 'plans/native-builds.json',
        source / 'plans/prepared.json', source / 'prepare/schema.yaml', root / 'manifest.json',
        source / 'prepare/relationship-contracts.json',
        source / 'prepare/functional-contracts-input.json', source / 'prepare/functional-contracts-output.json',
        root / 'selection-complete.json', Path(completed['summary']), output / 'input.json', output / 'result.json',
        library / 'libneug.so', library / 'check_index_rewrites',
        Path(__file__), Path(__file__).with_name('lsqb_count_semantics.py'),
        Path(__file__).with_name('count_graph_semantics.py'), Path(__file__).with_name('verify_bound_count_semantics.py')]
    summary = dict(status='passed_with_explicit_scope' if passed else 'failed',
        selected_generated_witnesses=len(rows), status_counts=dict(Counter(r['status'] for r in rows)), rows=rows,
        finite_proof_scope='selected Q1-Q3 generated explicit plan witnesses; physical proofs separate',
        other_queries='Q4-Q9 require separate semantic review and execution validation',
        implicit_rewrite_searches=0, used_for_selection=False, executes_queries=False,
        evidence_sha256={str(p): sha(p) for p in inputs + decisions})
    (output / 'summary.json').write_text(json.dumps(summary, indent=2) + '\n')
    print(json.dumps({k: v for k, v in summary.items() if k not in ('rows', 'evidence_sha256')}))
    if not passed:
        raise ValueError('Some selected generated COUNT witnesses lack their independent bound proof')


if __name__ == '__main__':
    main()
