"""Read-only inventory of literal-filtered generated views and ablation inputs.

This is structural evidence, not an implication prover or a semantic validator.
All workload queries must already be concrete literal Cypher. In particular, an
opaque computation prefix cannot be declared unfiltered from an empty local
predicate list. The suggested ablation removes only proved literal-filtered
definitions and their declared dependants, keeping the exact workload intact.
"""
import argparse
import hashlib
import json
from pathlib import Path

from myscripts.enumerate_bi_history import cypher_tokens


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                    separators=(',', ':')).encode()).hexdigest()


def walk(expression):
    yield expression
    for child in expression.get('children', []):
        yield from walk(child)


def _kind(expression):
    return expression.get('kind')


def classify_predicate(expression):
    """Keep the entire predicate, including OR, as one classification unit."""
    nodes = list(walk(expression))
    if any(_kind(node) not in range(8) for node in nodes):
        return 'unknown_expression_kind'
    if any(_kind(node) == 3 for node in nodes):
        return 'invalid_runtime_parameter'
    if any(_kind(node) in (6, 7) for node in nodes):
        return 'unknown_opaque_or_pattern_predicate'
    # LABEL is structural catalog typing, not a data-value workload filter.
    # Exclude only the complete label-only expression: a mixed OR that also
    # reads data still has data-filter evidence and must not be simplified.
    def data(node, in_label=False):
        label = in_label or (_kind(node) == 4 and str(node.get('name', '')).upper() == 'LABEL')
        return ((_kind(node) in (1, 2) and not label) or
                any(data(child, label) for child in node.get('children', [])))
    literals = [node for node in nodes if _kind(node) == 0]
    if data(expression) and literals:
        return 'literal_data_filter'
    if any(_kind(node) == 4 and str(node.get('name', '')).upper() == 'LABEL' for node in nodes):
        return 'schema_label_predicate'
    if not literals:
        return 'no_literal_in_predicate'
    return 'constant_only_predicate'


def classify_candidate(candidate):
    source = candidate.get('source_query', '')
    tokens = list(cypher_tokens(source))
    predicates = candidate.get('predicates')
    evidence = []
    for predicate in predicates or []:
        evidence.append({'classification': classify_predicate(predicate),
                         'predicate_sha256': fingerprint(predicate), 'predicate': predicate})
    invalid = (any(kind == 'parameter' for kind, _ in tokens) or
               any(row['classification'] == 'invalid_runtime_parameter' for row in evidence))
    literal = any(row['classification'] == 'literal_data_filter' for row in evidence)
    # Computation prefixes expose an opaque source SQL string, not all prior
    # stage predicates. A lexical WHERE is only a reason for uncertainty.
    opaque = candidate.get('kind') == 5 or predicates is None
    missing_structure = not evidence and any(kind == 'word' and text.upper() == 'WHERE'
                                            for kind, text in tokens)
    unknown = any(row['classification'].startswith('unknown_') for row in evidence)
    status = ('invalid_runtime_parameter' if invalid else 'literal_filtered' if literal else
              'unknown' if opaque or missing_structure or unknown else 'no_literal_data_filter')
    return {'id': candidate['id'], 'classification': status,
            'definition_sha256': fingerprint(candidate),
            'source_query_sha256': hashlib.sha256(source.encode()).hexdigest(),
            'definition_key': candidate.get('definition_key'), 'source_query': source,
            'predicate_evidence': evidence,
            'classification_complete': not (opaque or missing_structure or unknown or invalid),
            'reason': ('runtime parameters violate literal (Q,f) input' if invalid else
                       'computation or missing/opaque predicate structure' if opaque or missing_structure or unknown else
                       'classification uses bound predicate AST, not text/value search')}


def audit(enumeration, prepared=None, builds=None, problem=None, selections=None):
    prepared, builds = prepared or {}, builds or {}
    candidates = enumeration.get('candidates', [])
    by_id = {candidate['id']: candidate for candidate in candidates}
    if len(by_id) != len(candidates):
        raise ValueError('duplicate candidate identities')
    queries = enumeration.get('input', {}).get('queries', [])
    for query in queries:
        text = query.get('cypher', query.get('query', ''))
        if any(kind == 'parameter' for kind, _ in cypher_tokens(text)):
            raise ValueError('workload query contains runtime parameters: ' + query['id'])
    rows = [classify_candidate(candidate) for candidate in candidates]
    excluded = {row['id'] for row in rows if row['classification'] == 'literal_filtered'}
    direct = sorted(excluded)
    model_candidates = (problem or {}).get('candidates', [])
    dependencies = {candidate['id']: set(candidate.get('requires', []))
                    for candidate in model_candidates or candidates}
    if set(dependencies) - set(by_id):
        raise ValueError('model contains candidates absent from structural enumeration')
    if any(requires - set(by_id) for requires in dependencies.values()):
        raise ValueError('candidate dependency absent from structural enumeration')
    while True:
        more = {cid for cid, requires in dependencies.items() if requires & excluded} - excluded
        if not more:
            break
        excluded.update(more)
    decisions = []
    selected_by = {cid: [] for cid in by_id}
    for number, selection in enumerate(selections or []):
        selected = selection.get('selected')
        if selected is None:
            raise ValueError('selection row needs exact selected identities')
        if set(selected) - set(by_id):
            raise ValueError('selected candidate absent from structural enumeration')
        identity = {key: selection[key] for key in ('history', 'method', 'budget_bytes', 'decision') if key in selection}
        identity['selection_row'] = number
        for cid in selected:
            selected_by[cid].append(identity)
        decisions.append({**identity, 'selected': sorted(selected),
                          'literal_filtered_selected': sorted(set(selected) & set(direct)),
                          'ablation_excluded_selected': sorted(set(selected) & excluded)})
    for row in rows:
        row['selected_in'] = selected_by[row['id']]
        row['native_build_sha256'] = fingerprint(builds[row['id']]) if row['id'] in builds else None
    plans = prepared.get('pending_plans', [])
    if problem is not None:
        plans = [dict(plan, query_id=query['id']) for query in problem.get('queries', [])
                 for plan in query.get('plans', [])]
    if any(set(plan.get('requires', [])) - set(by_id) for plan in plans):
        raise ValueError('plan dependency absent from structural enumeration')
    affected = [{'query_id': plan['query_id'], 'plan_id': plan['id'],
                 'requires': sorted(plan.get('requires', [])), 'plan_sha256': fingerprint(plan)}
                for plan in plans if set(plan.get('requires', [])) & excluded]
    workload_identity = [(query['id'], query.get('frequency'), query.get('baseline_cost'))
                         for query in (problem or {}).get('queries', queries)]
    unknowns = [row['id'] for row in rows if not row['classification_complete']]
    invalids = [row['id'] for row in rows if row['classification'] == 'invalid_runtime_parameter']
    return {'status': 'invalid_literal_workload_contract' if invalids else 'completed_read_only_filter_audit',
            'scope': 'bound literal data predicates; opaque computation prefixes remain unknown',
            'candidate_count': len(rows), 'literal_filtered_count': len(direct),
            'unknown_or_partial_candidate_ids': unknowns, 'invalid_candidate_ids': invalids,
            'all_candidates_classified': not unknowns, 'candidates': rows, 'selections': decisions,
            'ablation_proposal': {
                'scope': 'known literal-filter candidates and declared dependency closure only',
                'complete_no_filter_ablation': not unknowns and problem is not None,
                'dependency_graph_source': 'priced_problem' if problem is not None else 'enumeration_metadata',
                'excluded_direct': direct, 'excluded_dependency_closure': sorted(excluded),
                'affected_plans': affected, 'workload_baseline_frequency_sha256': fingerprint(workload_identity),
                'retained_plan_sha256': fingerprint([plan for plan in plans if not set(plan.get('requires', [])) & excluded]),
                'input_mutated': False, 'costs_recomputed': False, 'selection_rerun': False},
            'database_calls': 0, 'semantic_equivalence_proved': False}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--enumeration', type=Path, required=True)
    for name in ('prepared', 'builds', 'problem', 'selections'):
        parser.add_argument('--' + name, type=Path)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args(argv)
    inputs, sources = {}, {}
    for name in ('enumeration', 'prepared', 'builds', 'problem', 'selections'):
        path = getattr(args, name)
        if path:
            raw = path.read_bytes()
            inputs[name] = json.loads(raw)
            sources[str(path.resolve())] = hashlib.sha256(raw).hexdigest()
    result = audit(**inputs)
    for path, digest in sources.items():
        if hashlib.sha256(Path(path).read_bytes()).hexdigest() != digest:
            raise ValueError('input changed during audit: ' + path)
    result['input_sha256'] = sources
    result['implementation_sha256'] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open('x', encoding='utf-8') as handle:
        json.dump(result, handle, indent=2, ensure_ascii=False)
        handle.write('\n')
    print(json.dumps({key: result[key] for key in ('status', 'candidate_count', 'literal_filtered_count')}))


if __name__ == '__main__':
    main()
