"""Replace declared producer outputs with automatic native materializations.

No benchmark names, manually designed indexes, or manually selected solutions
participate in this rule.  It recognizes a complete producer prefix on an
existing relationship carrier, proves its output/key mapping and total carrier
domain, then rewrites scoped weighted-path reads in the original consumer.
Generated text still requires result validation and complete-request timing.
"""
import hashlib
from functools import lru_cache
from pathlib import Path
import yaml

if __package__:
    from .enumerate_bi_history import validate_computation_source
    from .index_runtime_workload import bind_query_parameters
    from .rewrite_index_query import Unsupported, decode, ident, query_stages, signature, tokens, top_keyword
else:
    from enumerate_bi_history import validate_computation_source
    from index_runtime_workload import bind_query_parameters
    from rewrite_index_query import Unsupported, decode, ident, query_stages, signature, tokens, top_keyword


def _name(expression):
    ts = tokens(expression)
    if len(ts) != 1 or (ts[0]['kind'] != 'word' and not ts[0]['text'].startswith('`')):
        raise Unsupported('Producer graph keys must be unchanged identifier projections')
    return decode(ts[0]['text'])


def _tail_empty(query, stage):
    return not query[stage['tail']:].strip().strip(';').strip()


@lru_cache(maxsize=4)
def _schema(raw):
    return yaml.safe_load(raw)


def _all_relationship_endpoints(enumeration, relationship_type):
    """A label-restricted source cannot fill other branches of a shared type."""
    path = Path(enumeration['input']['schema'])
    raw = path.read_bytes()
    declared = enumeration['input'].get('schema_sha256')
    if declared and hashlib.sha256(raw).hexdigest() != declared:
        raise Unsupported('Producer schema changed since candidate enumeration')
    definitions = [row for row in _schema(raw)['schema']['edge_types']
                   if row['type_name'] == relationship_type]
    if len(definitions) != 1:
        raise Unsupported('Carrier schema requires one known relationship type')
    return {(pair['source_vertex'], pair['destination_vertex'])
            for pair in definitions[0]['vertex_type_pair_relations']}


def _complete_prefix(source, use, candidate):
    """Recheck the generated prefix against the authoritative producer text."""
    stages = query_stages(source['cypher'])
    if (use.get('scope') != 'prefix' or use.get('replaced_through_part') != len(stages) - 1
            or use.get('definitions') != [candidate['definition_key']]
            or len(use.get('reads', [])) != 1 or stages[-1]['keyword'] != 'RETURN'
            or not _tail_empty(source['cypher'], stages[-1])):
        raise Unsupported('Source replacement requires a checked complete final producer prefix')
    final = stages[-1]['items']
    generated = query_stages(candidate['source_query'])
    if len(generated) != len(stages) + 1 or generated[-2]['keyword'] != 'WITH':
        raise Unsupported('Candidate does not have the complete generated producer projection')
    if signature(source['cypher'][:stages[-1]['projection']]) != signature(
            candidate['source_query'][:generated[-2]['projection']]):
        raise Unsupported('Producer body changed since the prefix was generated')
    captured, returned = generated[-2]['items'], generated[-1]['items']
    arity = len(candidate['keys'])
    if (arity != 2 or len(captured) != len(final) + arity or len(returned) != arity + len(candidate['columns'])
            or not _tail_empty(candidate['source_query'], generated[-1])):
        raise Unsupported('Producer projection arity differs from its candidate')
    if any(signature(a['expression']) != signature(b['expression']) for a, b in zip(final, captured)):
        raise Unsupported('Candidate scalar computation differs from the complete producer')
    aliases = [item['alias'] for item in captured]
    if None in aliases or len(set(aliases)) != len(aliases):
        raise Unsupported('Generated producer captures must have unique aliases')
    output_positions = []
    for item in returned[arity:]:
        name = _name(item['expression'])
        if name not in aliases[:len(final)]:
            raise Unsupported('Candidate value is not a final producer output')
        output_positions.append(aliases.index(name))
    for i, item in enumerate(returned[:arity]):
        if _name(item['expression']) != aliases[len(final) + i]:
            raise Unsupported('Candidate reordered or changed its graph storage keys')
    return stages, final, captured[len(final):], output_positions


def _total_carrier_domain(enumeration, source, use, candidate, stages, key_captures):
    """Mandatory carrier scan followed only by row-preserving optional stages."""
    reltype = candidate['storage']['relationship_type']
    constraints = enumeration['input'].get('constraints', {}).get('relationships', [])
    if not any(c.get('unique_endpoints') and reltype in c.get('types', []) for c in constraints):
        raise Unsupported('Producer carrier requires declared unique endpoint pairs')
    keys = [_name(item['expression']) for item in key_captures]
    for stage in stages:
        # Keeping graph keys unchanged preserves their domain through grouping.
        retained = {_name(item['expression']) for item in stage['items']
                    if len(tokens(item['expression'])) == 1
                    and (item['alias'] is None or item['alias'] == _name(item['expression']))}
        if not set(keys).issubset(retained):
            raise Unsupported('Producer does not retain both graph keys through every projection')
    ts = tokens(source['cypher'])
    if any(top_keyword(ts, i, {'WHERE', 'LIMIT', 'SKIP', 'UNWIND', 'UNION', 'CALL', 'ORDER'})
           for i in range(len(ts))):
        raise Unsupported('Filtered or truncated producer domains are not total carrier materializations')
    matches = [i for i in range(len(ts)) if top_keyword(ts, i, {'MATCH'})]
    if not matches or any(i == 0 or ts[i - 1]['text'].upper() != 'OPTIONAL' for i in matches[1:]):
        raise Unsupported('Only an initial carrier MATCH and subsequent OPTIONAL MATCH are supported')
    qp = enumeration.get('query_parts', {}).get(source['id'] + '/0/0', {})
    clauses = qp.get('clauses', [])
    if not clauses or clauses[0].get('optional') or clauses[0].get('predicates'):
        raise Unsupported('Missing unfiltered mandatory carrier QueryPart proof')
    first = clauses[0]
    if len(first.get('relationships', [])) != 1 or len(first.get('nodes', [])) != 2:
        raise Unsupported('Producer mandatory domain must be exactly one relationship')
    rel = qp['relationships'][first['relationships'][0]]
    if not rel.get('directed') or rel.get('recursive') or rel.get('types') != [reltype]:
        raise Unsupported('Producer carrier type or direction differs from native storage')
    key_bindings = [qp['nodes'][rel[side]]['binding'] for side in ('source', 'destination')]
    if [use.get('aliases', {}).get(binding) for binding in key_bindings] != keys:
        raise Unsupported('Producer storage orientation differs from its mandatory carrier')
    key_labels = [set(qp['nodes'][rel[side]]['labels']) for side in ('source', 'destination')]
    all_pairs = _all_relationship_endpoints(enumeration, reltype)
    if not all_pairs or any(a not in key_labels[0] or b not in key_labels[1] for a, b in all_pairs):
        raise Unsupported('Producer labels do not cover every typed endpoint branch of the relationship')
    return {'rule': 'unfiltered_unique_carrier_optional_key_preserving_prefix',
            'relationship_type': reltype, 'source_keys': keys,
            'typed_endpoint_pairs': sorted([list(pair) for pair in all_pairs]),
            'unique_endpoints': True, 'total_carrier_domain': True}


def replace_weight_reads(query, relationship_type, original, replacement):
    """Change a weight only inside paths of its declared relationship type.

    Replacing a property spelling globally could silently change another edge
    type or variable. Unsupported occurrences reject the whole substitution.
    """
    ts, edits, consumed = tokens(query), [], set()
    _check_consumer_graph_reads(query, ts, original)
    for start, token in enumerate(ts):
        if token['text'] != '[':
            continue
        end = next((j for j in range(start + 1, len(ts))
                    if ts[j]['text'] == ']' and ts[j]['depth'] == token['depth']), None)
        if end is None:
            raise Unsupported('Unclosed relationship path')
        path = ts[start + 1:end]
        weights = [j for j in range(start + 1, end)
                   if ts[j]['kind'] == 'word' and ts[j]['text'].upper() == 'WSHORTEST']
        if not weights:
            continue
        for weight in weights:
            if weight + 3 >= end or ts[weight + 1]['text'] != '(' or ts[weight + 3]['text'] != ')':
                raise Unsupported('Unsupported weighted-path argument')
            if decode(ts[weight + 2]['text']) != original:
                continue
            prefix = ts[start + 1:weight]
            names = [decode(prefix[j + 1]['text']) for j in range(len(prefix) - 1)
                     if prefix[j]['text'] == ':']
            if names != [relationship_type] or any(t['text'] == '|' for t in prefix):
                raise Unsupported('Weight access uses a different or mixed relationship domain')
            edits.append((ts[weight + 2]['begin'], ts[weight + 2]['end'], ident(replacement)))
            consumed.add(weight + 2)
            binder = None
            if weight + 5 < end and ts[weight + 4]['text'] == '(':
                binder = decode(ts[weight + 5]['text'])
            for j in range(weight + 4, end):
                if decode(ts[j]['text']) != original or ts[j]['kind'] == 'string':
                    continue
                if j < 2 or ts[j - 1]['text'] != '.' or decode(ts[j - 2]['text']) != binder:
                    raise Unsupported('Weight property is outside the scoped relationship predicate')
                edits.append((ts[j]['begin'], ts[j]['end'], ident(replacement)))
                consumed.add(j)
    for i, token in enumerate(ts):
        if decode(token['text']) != original or token['kind'] == 'string':
            continue
        if ((i and ts[i - 1]['text'] == '.') or
                (i > 1 and ts[i - 1]['text'] == '(' and ts[i - 2]['text'].upper() == 'WSHORTEST')):
            if i not in consumed:
                raise Unsupported('Consumer has an unsupported occurrence of the producer property')
    if not edits:
        raise Unsupported('Consumer has no supported read of this producer output')
    for begin, end, value in sorted(set(edits), reverse=True):
        query = query[:begin] + value + query[end:]
    return query


def _check_consumer_graph_reads(query, ts, original):
    """Fail closed for graph/property observations not covered by substitution.

    The native alternative adds fields and leaves the original producer field
    unpopulated. Dynamic lookup, property maps, or returning graph values can
    therefore observe a different graph even when WSHORTEST was rewritten.
    This gate deliberately supports only static scalar observations and plain
    graph bindings carried across WITH; it is not a general Cypher type checker.
    """
    graph_names, declarations = set(), set()
    clause_words = {'MATCH', 'OPTIONAL', 'WITH', 'RETURN', 'WHERE', 'UNWIND',
                    'ORDER', 'LIMIT', 'SKIP', 'CALL', 'UNION'}
    for i, token in enumerate(ts):
        text = decode(token['text'])
        if (text == original and i + 1 < len(ts) and ts[i + 1]['text'] == ':'
                and token['kind'] != 'string'):
            raise Unsupported('Producer property maps are not a proved consumer read')
        if token['kind'] == 'word' and token['text'].upper() in {'PROPERTIES', 'KEYS'} and i + 1 < len(ts) and ts[i + 1]['text'] == '(':
            raise Unsupported('Whole property-map observations are unsupported for producer elimination')
        if token['text'] == '[' and i:
            previous = ts[i - 1]
            # Numeric list indexing is used by ordinary scalar result lists.
            # String/parameter/computed lookup can access an unfilled property.
            receiver = (previous['kind'] == 'word' or previous['text'].startswith('`')
                        or previous['text'] in (')', ']'))
            if receiver and not (i + 2 < len(ts) and ts[i + 1]['text'].isdigit() and ts[i + 2]['text'] == ']'):
                raise Unsupported('Dynamic or graph property lookup is unsupported for producer elimination')
        if not top_keyword(ts, i, {'MATCH'}):
            continue
        end = next((j for j in range(i + 1, len(ts)) if top_keyword(ts, j, clause_words)), len(ts))
        for j in range(i + 1, end - 1):
            if ts[j]['depth'] != 0 or ts[j]['text'] not in ('(', '['):
                continue
            if ts[j]['text'] == '[':
                close = next((k for k in range(j + 1, end)
                              if ts[k]['text'] == ']' and ts[k]['depth'] == 0), end)
                if any(t['text'] == '{' for t in ts[j + 1:close]):
                    raise Unsupported('Relationship property maps are unsupported for producer elimination')
            binding = ts[j + 1]
            if binding['kind'] == 'word' or binding['text'].startswith('`'):
                graph_names.add(decode(binding['text']))
                declarations.add(j + 1)
    # Recursive predicates bind a relationship and node independently of the
    # outer path variable. Their graph-value uses need the same restrictions.
    for i, token in enumerate(ts):
        if token['text'].upper() != 'WSHORTEST' or i + 8 >= len(ts):
            continue
        if ts[i + 4]['text'] == '(' and ts[i + 6]['text'] == ',':
            for index in (i + 5, i + 7):
                graph_names.add(decode(ts[index]['text']))
                declarations.add(index)
    stages = query_stages(query)
    with_ranges = [(stage['projection'], stage['tail']) for stage in stages if stage['keyword'] == 'WITH']
    # Propagate only direct graph aliases; opaque functions cannot create a
    # graph alias because their graph arguments are rejected below.
    for stage in stages:
        for item in stage['items']:
            parts = tokens(item['expression'])
            if stage['keyword'] == 'RETURN' and item['expression'].strip() == '*':
                raise Unsupported('Graph-valued star output is unsupported for producer elimination')
            if len(parts) == 1 and decode(parts[0]['text']) in graph_names and item.get('alias'):
                graph_names.add(item['alias'])
    for i, token in enumerate(ts):
        if (token['kind'] != 'word' and not token['text'].startswith('`')) or decode(token['text']) not in graph_names:
            continue
        previous = ts[i - 1]['text'].upper() if i else ''
        following = ts[i + 1]['text'].upper() if i + 1 < len(ts) else ''
        if i in declarations or previous in ('.', ':', 'AS'):
            continue
        if following == '.':
            continue  # Individual producer-property reads are checked separately.
        if following == 'IS':
            continue  # Graph NULL predicates do not inspect properties.
        if (previous == '(' and i > 1 and ts[i - 2]['text'].upper() in {'COST', 'LENGTH', 'ID', 'LABEL'}
                and following == ')'):
            continue
        if (token['depth'] == 0 and previous in ('WITH', ',', 'DISTINCT') and
                following in (',', 'AS', 'WITH', 'RETURN', 'MATCH', 'OPTIONAL', 'WHERE', 'ORDER', 'LIMIT', ';')
                and any(begin <= token['begin'] < end for begin, end in with_ranges)):
            continue  # Carry a bound graph object, without exposing its value.
        raise Unsupported('Unproved graph-valued consumer expression: ' + decode(token['text']))


def materialized_source_consumer(enumeration, consumer, grouped, candidates, accesses, source_ids):
    """Return a complete consumer and proofs, or reject the complete bundle."""
    queries = {q['id']: q for q in enumeration['input']['queries']}
    if not source_ids or grouped.get(consumer['id']) or set(grouped) != set(source_ids):
        raise Unsupported('Source elimination currently requires every producer and no consumer-local rewrite')
    rewritten, proofs, required = consumer['cypher'], [], []
    for sid in source_ids:
        source = queries[sid]
        if source.get('depends_on') or source.get('computation_source_query_ids'):
            raise Unsupported('Nested producer substitutions require a separate dependency proof')
        choices = grouped[sid]
        if len(choices) != 1 or len(choices[0].get('candidate_ids', [])) != 1:
            raise Unsupported('A producer must be supplied by one complete prefix')
        use = choices[0]
        cid = use['candidate_ids'][0]
        candidate, access = candidates[cid], accesses[cid]
        for text in (source['cypher'], candidate['source_query']):
            validate_computation_source(text, sid)
            if any(t['kind'] == 'parameter' for t in tokens(text)):
                raise Unsupported('Runtime parameters cannot enter materialized producer definitions')
        validation = candidate.get('validation', {})
        if validation.get('source_binding') != 'passed' or validation.get('semantic_proof') != 'rule_checked_under_declared_contracts':
            raise Unsupported('Automatic producer candidate is not admitted by source validation')
        storage = candidate['storage']
        if (storage.get('kind') != 'edge' or not storage.get('unique_key')
                or access.get('native_kind') != 'edge' or not access.get('presence_property')):
            raise Unsupported('Source substitution requires a native existing-edge carrier with presence')
        stages, final, key_captures, output_positions = _complete_prefix(source, use, candidate)
        domain = _total_carrier_domain(enumeration, source, use, candidate, stages, key_captures)
        projections = source.get('computation_source_spec', {}).get('catalog_projections', [])
        if len(projections) != 1:
            raise Unsupported('Producer requires one declared relationship property projection')
        projection = projections[0]
        if (projection.get('kind') != 'edge' or projection.get('relationship_type') != storage['relationship_type']
                or len(projection.get('key_columns', [])) != 2):
            raise Unsupported('Declared producer output has an incompatible native carrier')
        if [signature(final[i]['expression']) for i in projection['key_columns']] != [
                signature(k['expression']) for k in key_captures]:
            raise Unsupported('Declared output keys differ from candidate key order')
        position = projection['value_column']
        if position not in output_positions:
            raise Unsupported('Candidate does not materialize the declared final scalar')
        column = output_positions.index(position)
        if candidate['columns'][column]['type'] != projection['type']:
            raise Unsupported('Declared producer scalar type differs from the candidate')
        replacement = access['value_properties'][column]
        rewritten = replace_weight_reads(rewritten, projection['relationship_type'], projection['property'], replacement)
        proofs.append({'source_id': sid, 'candidate_id': cid, 'domain': domain,
                       'property': projection['property'], 'replacement_property': replacement,
                       'presence_property': access['presence_property'],
                       'source_sha256': hashlib.sha256(source['cypher'].encode()).hexdigest(),
                       'value_column': column, 'producer_execution': 'eliminated_by_complete_materialization',
                       'runtime_admission': 'Require complete native presence/value validation and consumer result equality'})
        required.append(cid)
    return {'status': 'rewritten', 'cypher': rewritten, 'requires': sorted(required),
            'evidence': {'proof': 'complete producer prefixes substituted through declared native relationship outputs',
                         'producer_substitutions': proofs, 'full_query_replanned': False,
                         'execution_equivalence': 'must_be_checked_separately'}}


def original_producer_commands(enumeration, source_ids, source_root):
    """Load hash-bound original online updates for a complete-request baseline.

    These are provenance sources, not manually chosen index definitions. A
    caller must use owned clones and time all commands and the consumer in one
    sequential sample; read-only SELECT estimates cannot replace those costs.
    """
    queries = {q['id']: q for q in enumeration['input']['queries']}
    root, commands = Path(source_root).resolve(), []
    for sid in source_ids:
        source = queries[sid]
        declaration = source.get('computation_source_spec', {}).get('provenance', {})
        path = (root / declaration['file']).resolve()
        if root not in path.parents:
            raise ValueError('Producer provenance escapes the declared source root')
        text = path.read_text()
        if hashlib.sha256(text.encode()).hexdigest() != declaration.get('sha256'):
            raise ValueError('Original producer provenance hash mismatch')
        commands.append(text)
    return commands


def prepare_pipeline_request_jobs(enumeration, proposal, diagnostic_jobs, parameters, source_root, *, request_id):
    """Executable baseline/automatic jobs, not an admitted cost observation.

    The baseline executes the original provenance-bound producer updates inside
    every sample. The automatic arm reads prebuilt final native fields. The
    caller must qualify all materialized fields and validate request results
    before forwarding real measurements to selection.
    """
    if proposal.get('status') != 'unpriced_diagnostic':
        raise ValueError('Expected an explicit unpriced automatic pipeline proposal')
    queries = {q['id']: q for q in enumeration['input']['queries']}
    consumer = queries[proposal['query_id']]
    source_ids = proposal['source_ids']
    if set(source_ids) != set(consumer.get('computation_source_query_ids', [])):
        raise ValueError('Pipeline proposal does not cover the declared producer sources')
    jobs = {job['id']: job for job in diagnostic_jobs}
    automatic = jobs[proposal['job_id']]
    commands = original_producer_commands(enumeration, source_ids, source_root)
    result = {}
    for arm, text, online in (('baseline', consumer['cypher'], commands),
                              ('automatic', automatic['cypher'], [])):
        result[arm] = {'id': request_id + '-' + arm,
                       'cypher': bind_query_parameters(text, consumer, parameters),
                       'online_commands': online, 'pipeline_contract': 'full_request',
                       'prerequisites_verified': False,
                       'admission_note': 'Requires complete materialized presence/value validation and baseline/automatic result equality',
                       'requires': proposal['requires'] if arm == 'automatic' else []}
    return result
