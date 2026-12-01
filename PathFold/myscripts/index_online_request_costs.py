"""Explicit point estimates for a restricted complete online update request.

The compiler preserves the original relationship identity and every original
read/aggregate expression.  It proves a mechanical correspondence to the
declared read-only source; provenance prose alone is not an equivalence proof.
The cost model then adds declared lookup, write and transaction work.  All
coefficients and distribution assumptions are inputs, never measured latency
or bounds.  Offline view construction and maintenance are outside this model.
"""
from __future__ import annotations

import hashlib
import json
from fractions import Fraction

if __package__:
    from .rewrite_index_query import Unsupported, decode, ident, query_stages, signature, tokens, top_keyword
else:
    from rewrite_index_query import Unsupported, decode, ident, query_stages, signature, tokens, top_keyword


_AGGREGATES = {"COUNT", "SUM", "MIN", "MAX", "AVG", "COLLECT", "STDDEV", "STDDEV_POP"}
_FORBIDDEN = {"WHERE", "RETURN", "LIMIT", "SKIP", "ORDER", "UNWIND", "UNION", "CALL",
              "CREATE", "MERGE", "DELETE", "DETACH", "REMOVE", "FOREACH", "COPY", "LOAD"}
_COEFFICIENTS = ("property_lookup", "current_carrier_lookup", "reverse_adjacency_probe", "endpoint_carrier_probe",
                 "scalar_write", "transaction_record", "producer_dispatch", "producer_commit",
                 "handoff", "consumer_dispatch")


def _sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def _number(value, name, *, positive=False):
    if isinstance(value, bool) or value is None:
        raise ValueError(name + " requires an explicit finite number")
    try:
        value = Fraction(str(value))
    except (ValueError, TypeError, ZeroDivisionError) as error:
        raise ValueError(name + " requires an explicit finite number") from error
    if value < 0 or (positive and not value):
        raise ValueError(name + " must be " + ("positive" if positive else "nonnegative"))
    return value


def _name(expression):
    try:
        ts = tokens(expression)
    except Unsupported:
        return None
    return decode(ts[0]['text']) if len(ts) == 1 and (ts[0]['kind'] == 'word' or ts[0]['text'].startswith('`')) else None


def _aggregate(expression):
    ts = tokens(expression)
    calls = [i for i, token in enumerate(ts[:-1]) if token['kind'] == 'word'
             and token['text'].upper() in _AGGREGATES and ts[i + 1]['text'] == '(']
    if not calls:
        return False
    closes = [i for i, t in enumerate(ts) if t['text'] == ')' and t['depth'] == 0]
    if calls != [0] or closes != [len(ts) - 1]:
        raise Unsupported('Only a complete aggregate call is supported in a producer projection')
    return True


def compile_terminal_edge_update(source, original_text, carrier_contract):
    """Compile one hash-bound terminal SET, retaining its exact read body.

    ``carrier_contract`` must explicitly name the relationship/source/destination
    labels and give carrier_count and statistics_sha256. Legacy endpoint sources
    additionally require unique_endpoints; a mechanically proved DISTINCT seed
    preserves per-carrier values without that assertion.
    It describes the initial typed carrier domain, not all edges of a mixed type.
    The supported producer scans that whole domain, only adds OPTIONAL MATCH
    and carrier-preserving WITH clauses, and assigns one scalar once per carrier.
    Unknown syntax and multiplicity proofs fail closed.
    """
    spec = source.get('computation_source_spec', {})
    provenance = spec.get('provenance', {})
    if not provenance.get('file') or provenance.get('sha256') != _sha(original_text):
        raise Unsupported('Original producer provenance file/SHA is missing or mismatched')
    normalization = spec.get('automatic_source_normalization', {})
    distinct_source = None
    if normalization.get('rule') == 'terminal_edge_set_distinct_endpoint_source_v1':
        from myscripts.index_terminal_source_normalization import derive_terminal_edge_source
        distinct_source = derive_terminal_edge_source(original_text, expected_sha256=provenance['sha256'])
        if (normalization != {key: value for key, value in distinct_source.items() if key != 'cypher'}
                or source['cypher'] != distinct_source['cypher']):
            raise Unsupported('Automatic endpoint source proof or exact source text changed')
    if source.get('depends_on') or source.get('computation_source_query_ids'):
        raise Unsupported('Nested online producer dependencies are not proved')
    ts = tokens(original_text)
    if any(t['kind'] == 'parameter' for t in ts + tokens(source['cypher'])) or source.get('parameter_types'):
        raise Unsupported('Parameterized producer materializations are unsupported')
    semicolons = [i for i, t in enumerate(ts) if t['text'] == ';']
    if semicolons and semicolons != [len(ts) - 1]:
        raise Unsupported('Expected one original producer statement')
    if semicolons:
        ts = ts[:-1]
    sets = [i for i in range(len(ts)) if top_keyword(ts, i, {'SET'})]
    if len(sets) != 1 or any(top_keyword(ts, i, _FORBIDDEN) for i in range(len(ts))):
        raise Unsupported('Expected only MATCH/OPTIONAL/WITH and one terminal SET')
    at = sets[0]
    lhs = ts[at + 1:at + 5]
    if len(lhs) != 4 or lhs[1]['text'] != '.' or lhs[3]['text'] != '=' or not _name(lhs[0]['text']) or not _name(lhs[2]['text']):
        raise Unsupported('SET must assign one statically named carrier property')
    rhs_tokens = ts[at + 5:]
    if not rhs_tokens or any(t['text'] == ',' and t['depth'] == 0 for t in rhs_tokens):
        raise Unsupported('SET must have one scalar assignment')
    carrier, property_name = decode(lhs[0]['text']), decode(lhs[2]['text'])
    rhs = original_text[rhs_tokens[0]['begin']:rhs_tokens[-1]['end']]
    if _aggregate(rhs):
        raise Unsupported('Terminal SET must use a scalar RHS after all aggregate projections')
    if any(_name(t['text']) == carrier for t in rhs_tokens):
        raise Unsupported('Self/carrier reads in the assignment require a separate dependency proof')
    # A deliberately small grammar for the initial complete directed carrier.
    pattern = ['MATCH', '(', None, ':', None, ')', '-', '[', None, ':', None, ']', '-', '>', '(', None, ':', None, ')']
    if len(ts) < len(pattern) or any(expected is not None and ts[i]['text'].upper() != expected
                                    for i, expected in enumerate(pattern)):
        raise Unsupported('Expected one initial fully typed directed relationship carrier')
    if any(_name(ts[i]['text']) is None for i in (2, 4, 8, 10, 15, 17)):
        raise Unsupported('Carrier identifiers must be static names')
    a, alabel, relation, rlabel, b, blabel = [decode(ts[i]['text']) for i in (2, 4, 8, 10, 15, 17)]
    if relation != carrier or len({a, b, carrier}) != 3:
        raise Unsupported('SET carrier differs from the initial relationship identity')
    required = {'relationship_type': rlabel, 'source_label': alabel, 'destination_label': blabel}
    if distinct_source is None:
        required['unique_endpoints'] = True
    if any(carrier_contract.get(k) != v for k, v in required.items()):
        raise Unsupported('Typed unique carrier contract does not match the original MATCH')
    count = _number(carrier_contract.get('carrier_count'), 'carrier_count')
    if count.denominator != 1 or not carrier_contract.get('statistics_sha256'):
        raise Unsupported('Carrier count needs an integer count and explicit statistics provenance')
    matches = [i for i in range(len(ts)) if top_keyword(ts, i, {'MATCH'})]
    if any(i == 0 or ts[i - 1]['text'].upper() != 'OPTIONAL' for i in matches[1:]):
        raise Unsupported('Further mandatory MATCH changes the complete carrier domain')
    if len(ts) <= 19 or ts[19]['text'].upper() not in {'OPTIONAL', 'WITH', 'SET'}:
        raise Unsupported('Initial MATCH contains additional patterns or clauses')
    read = original_text[:ts[at]['begin']] + 'RETURN ' + ident(carrier) + ' AS __online_carrier, ' + rhs + ' AS __online_value;'
    stages = query_stages(read)
    edits = [(ts[8]['begin'], ts[8]['end'], '')]
    allowed_carrier_positions = {ts[8]['begin']}
    unique, previous = True, ts[18]['end']
    for stage in stages[:-1]:
        if stage['keyword'] != 'WITH':
            raise Unsupported('Unexpected producer projection')
        if any(t['begin'] >= previous and t['begin'] < stage['projection'] and t['text'].upper() == 'OPTIONAL' for t in ts):
            unique = False
        retained = {_name(item['expression']) for item in stage['items']
                    if item['alias'] is None or item['alias'] == _name(item['expression'])}
        if carrier not in retained:
            raise Unsupported('Every WITH must retain the original carrier identity unchanged')
        if any(item['alias'] in {a, b, carrier} and item['alias'] != _name(item['expression']) for item in stage['items']):
            raise Unsupported('Producer projections cannot shadow carrier or endpoint identities')
        aggregates = [_aggregate(item['expression']) for item in stage['items']]
        if any(aggregates):
            if any(not agg and _name(item['expression']) not in {a, b, carrier}
                   for item, agg in zip(stage['items'], aggregates)):
                raise Unsupported('Additional aggregate group keys can assign one carrier multiple times')
            unique = True
        elif stage['distinct'] and all(_name(item['expression']) in {a, b, carrier} for item in stage['items']):
            unique = True
        rendered = []
        for item in stage['items']:
            if _name(item['expression']) == carrier:
                rendered.extend(ident(k) for k in (a, b) if k not in retained)
                for t in ts:
                    if stage['projection'] < t['begin'] < stage['tail'] and _name(t['text']) == carrier:
                        allowed_carrier_positions.add(t['begin'])
            else:
                if any(_name(t['text']) == carrier for t in tokens(item['expression'])):
                    raise Unsupported('Carrier-valued expressions are not preserved by endpoint normalization')
                rendered.append(item['original'])
        edits.append((stage['projection'], stage['tail'], 'WITH ' + ('DISTINCT ' if stage['distinct'] else '') + ', '.join(rendered) + ' '))
        previous = stage['tail']
    if any(t['begin'] >= previous and t['begin'] < ts[at]['begin'] and t['text'].upper() == 'OPTIONAL' for t in ts):
        unique = False
    if not unique:
        raise Unsupported('The final assignment is not proved to occur once per carrier')
    if any(_name(t['text']) == carrier and t['begin'] not in allowed_carrier_positions for t in ts[:at]):
        raise Unsupported('Original carrier has unsupported non-projection uses')
    projections = spec.get('catalog_projections', [])
    if len(projections) != 1:
        raise Unsupported('Exactly one declared source property projection is required')
    projection = projections[0]
    if any(projection.get(k) != v for k, v in {
            'kind': 'edge', 'relationship_type': rlabel, 'property': property_name,
            'key_columns': [0, 1], 'value_column': 2}.items()) or not projection.get('type'):
        raise Unsupported('Declared source output does not match the original scalar SET')
    normalized = original_text[:ts[at]['begin']]
    for begin, end, replacement in sorted(edits, reverse=True):
        normalized = normalized[:begin] + replacement + normalized[end:]
    normalized += 'RETURN ' + ident(a) + ', ' + ident(b) + ', ' + rhs + ' AS ' + ident(property_name) + ';'
    if distinct_source is not None:
        normalized = distinct_source['cypher']
    # Statement terminators are not semantic differences.
    normsig = lambda text: tuple(s for s in signature(text) if s[1] != ';')
    if normsig(normalized) != normsig(source['cypher']):
        raise Unsupported('Declared read source is not the checked normalization of the original update')
    return {'schema': 'terminal_edge_update_v1', 'source_id': source['id'],
            'original_sha256': _sha(original_text), 'original_file': provenance['file'],
            'normalized_source_sha256': _sha(source['cypher']), 'read_cypher': read, 'read_sha256': _sha(read),
            'carrier': carrier, 'property': property_name, 'value_type': projection['type'],
            'carrier_contract': dict(carrier_contract), 'assignment_rows': int(count),
            'assignment_count_per_row': 1, 'row_count_basis': 'complete_typed_carrier_domain_not_planner_output_rows',
            'proof': 'original_carrier_preserved_one_terminal_assignment_checked_endpoint_normalization',
            **({'automatic_source_normalization': normalization,
                'endpoint_uniqueness_required': False} if distinct_source is not None else {})}


def _model(model):
    if not isinstance(model.get('cost_unit'), str) or not model['cost_unit']:
        raise ValueError('A named common estimated cost_unit is required')
    contract = model.get('request_contract', {})
    if any(contract.get(k) != v for k, v in {
        'scope': 'full_request', 'source_execution': 'once_per_request',
        'ordering': 'sequential_producers_then_consumer', 'read_your_writes': True,
        'offline_build_and_maintenance': 'excluded'}.items()):
        raise ValueError('An explicit complete online request contract is required')
    if contract.get('transaction_mode') not in {'statement_transactions', 'ap_direct'} or not contract.get('transaction_assumption'):
        raise ValueError('Online transaction semantics must be explicit')
    coefficients = {name: _number(model.get('coefficients', {}).get(name), name)
                    for name in _COEFFICIENTS}
    if not coefficients['scalar_write'] or not coefficients['property_lookup']:
        raise ValueError('Online property lookup and scalar write work cannot be silently zero')
    if not model.get('coefficient_assumption'):
        raise ValueError('Uncalibrated coefficient assumptions must be recorded')
    return coefficients


def _model_fingerprint(model):
    return _sha(json.dumps(model, sort_keys=True, separators=(',', ':'), allow_nan=False))


def estimate_online_producer(compiled, read_estimate, model, *, lookup_assumption, computation_contract=None):
    """Add all declared online operation categories to complete read work.

    read_estimate = {cypher_sha256, cost_unit, work, rows}.  The caller must plan
    ``read_cypher`` and estimate its complete read operator tree. Alternatively,
    its checked normalized source or a proved complete rewrite is accepted,
    with explicit extra endpoint-to-carrier recovery work. Cardinality
    inaccuracies remain visible; writes use the proven carrier domain instead.
    lookup_assumption explicitly supplies reverse_probes_per_assignment and a
    named basis (e.g. uniform indegree); it is not a rigorous latency bound.
    """
    coefficients = _model(model)
    if compiled.get('schema') != 'terminal_edge_update_v1':
        raise ValueError('A compiled original producer contract is required')
    if read_estimate.get('cost_unit') != model['cost_unit']:
        raise ValueError('Read estimate must use the common estimated cost unit')
    read_sha = read_estimate.get('cypher_sha256')
    normalized = read_sha == compiled['normalized_source_sha256']
    if computation_contract is not None:
        if any(computation_contract.get(k) != v for k, v in {
                'scope': 'complete_normalized_source_rewrite',
                'source_basis_sha256': compiled['normalized_source_sha256'],
                'rewritten_cypher_sha256': read_sha,
                'semantic_proof': 'rule_checked_under_declared_contracts'}.items()):
            raise ValueError('Rewritten computation needs an exact complete-source proof')
        requires = computation_contract.get('requires')
        if not isinstance(requires, list) or any(not isinstance(cid, str) or not cid for cid in requires) or len(set(requires)) != len(requires):
            raise ValueError('Rewritten computation needs explicit unique candidate dependencies')
        normalized = True
    if not read_sha or (read_sha != compiled['read_sha256'] and not normalized):
        raise ValueError('Read estimate must describe the compiled or proved normalized complete computation')
    work = _number(read_estimate.get('work'), 'complete read work')
    rows = _number(read_estimate.get('rows'), 'estimated read output rows')
    if not lookup_assumption.get('basis'):
        raise ValueError('Carrier lookup distribution/count assumptions must be explicit')
    probes = _number(lookup_assumption.get('reverse_probes_per_assignment'), 'reverse adjacency probes')
    copies = _number(lookup_assumption.get('scalar_write_copies'), 'scalar write copies', positive=True)
    records = _number(lookup_assumption.get('transaction_records_per_assignment'), 'transaction records')
    commits = _number(lookup_assumption.get('commits_per_producer'), 'producer commits')
    endpoint_probes = (_number(lookup_assumption.get('endpoint_probes_per_assignment'), 'endpoint carrier probes')
                       if normalized else Fraction())
    n = Fraction(compiled['assignment_rows'])
    if n and not probes:
        raise ValueError('A nonempty carrier needs explicit nonzero reverse lookup work')
    if n and normalized and (not endpoint_probes or not coefficients['endpoint_carrier_probe']):
        raise ValueError('Normalized endpoint output needs explicit nonzero carrier recovery work')
    if model['request_contract']['transaction_mode'] == 'statement_transactions' and (not records or not commits):
        raise ValueError('Transactional updates require explicit record and commit counts')
    counts = {'property_lookup': n, 'current_carrier_lookup': n,
              'endpoint_carrier_probe': n * endpoint_probes,
              'reverse_adjacency_probe': n * probes, 'scalar_write': n * copies,
              'transaction_record': n * records, 'producer_dispatch': Fraction(1),
              'producer_commit': commits, 'handoff': Fraction(1)}
    terms = {name: {'count': str(count), 'unit_cost': str(coefficients[name]),
                    'work': str(count * coefficients[name])} for name, count in counts.items()}
    total = work + sum((count * coefficients[name] for name, count in counts.items()), Fraction())
    return {'source_id': compiled['source_id'], 'cost_unit': model['cost_unit'], 'work': str(total),
            'read_work': str(work), 'read_estimated_rows': str(rows), 'assignment_rows': int(n),
            'terms': terms, 'lookup_assumption': dict(lookup_assumption),
            'computation_representation': 'normalized_endpoints' if normalized else 'original_carrier_identity',
            'computation_contract': computation_contract, 'read_sha256': read_sha,
            'compiled': compiled, 'request_contract': model['request_contract'],
            'model_fingerprint': _model_fingerprint(model),
            'coefficient_assumption': model['coefficient_assumption'],
            'status': 'uncalibrated_complete_online_producer_point_estimate', 'runtime_bound': None}


def estimate_complete_request(consumer_estimate, producer_estimates, model, *, expected_source_ids):
    """Compose exactly the declared remaining producers and complete consumer.

    A fully materialized replacement has expected_source_ids=[] and no online
    producers. Semantic materialization proof remains the caller's obligation.
    This function must not choose a different plan for individual parameters.
    """
    coefficients = _model(model)
    if (not isinstance(expected_source_ids, (list, tuple))
            or any(not isinstance(sid, str) or not sid for sid in expected_source_ids)
            or len(set(expected_source_ids)) != len(expected_source_ids)):
        raise ValueError('The remaining online source IDs must be an explicit unique list')
    source_ids = [estimate['source_id'] for estimate in producer_estimates]
    if len(set(source_ids)) != len(source_ids) or sorted(source_ids) != sorted(expected_source_ids):
        raise ValueError('Every declared online producer must be counted exactly once')
    estimates = [consumer_estimate] + list(producer_estimates)
    if any(estimate.get('cost_unit') != model['cost_unit'] for estimate in estimates):
        raise ValueError('Complete request stages must share the same estimated cost unit')
    if any(estimate.get('request_contract') != model['request_contract'] for estimate in producer_estimates):
        raise ValueError('Producer and request transaction contracts differ')
    if any(estimate.get('model_fingerprint') != _model_fingerprint(model) for estimate in producer_estimates):
        raise ValueError('Producer and request cost-model coefficients differ')
    if not consumer_estimate.get('cypher_sha256') or consumer_estimate.get('scope') != 'complete_consumer':
        raise ValueError('A hash-bound complete consumer estimate is required')
    total = sum((_number(estimate.get('work'), 'stage work') for estimate in estimates), Fraction())
    total += coefficients['consumer_dispatch']
    return {'cost_unit': model['cost_unit'], 'work': str(total), 'producer_source_ids': source_ids,
            'producer_work': [estimate['work'] for estimate in producer_estimates],
            'consumer_work': str(_number(consumer_estimate['work'], 'consumer work')),
            'consumer_sha256': consumer_estimate['cypher_sha256'],
            'consumer_dispatch_work': str(coefficients['consumer_dispatch']),
            'request_contract': model['request_contract'],
            'model_fingerprint': _model_fingerprint(model),
            'status': 'uncalibrated_complete_request_point_estimate', 'runtime_bound': None}
