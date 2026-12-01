"""Identify and bind stage cardinalities to their actual semantic scope.

A projection signature alone does not prove equivalent input populations.
Profiles are reusable only for an identical canonical prefix, data snapshot,
query scope and typed parameters. Cross-rewrite mappings need a separate proof;
this module deliberately does not infer one from matching aliases.
"""
import hashlib
import json
import re
from collections import Counter

from .rewrite_index_query import query_stages, signature, tokens


PROFILE_VERSION = 2


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'),
                                     ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def parameter_fingerprint(parameters, parameter_types=None):
    # JSON encodings distinguish strings, numbers, booleans and NULL; declared
    # Cypher types additionally distinguish an INT64 from a temporal value.
    return fingerprint({'values': parameters, 'declared_types': parameter_types or {}})


def query_parameter_types(config, query_id):
    return config.get('query_parameter_types', {}).get(query_id,
        config.get('query_parameter_specs', {}).get(query_id, {}).get('parameter_types'))


def distinct_boundaries(cypher):
    """Only unique WITH DISTINCT projections followed by another read stage.

    These records can transfer only between semantically validated rewrites of
    the same original query and parameters. A matching projection alone is not
    an equivalence proof between arbitrary queries.
    """
    output = []
    name = r'[A-Za-z_][A-Za-z_0-9]*'
    for stage in query_stages(cypher):
        if stage['keyword'] != 'WITH' or not stage['distinct']:
            continue
        suffix = cypher[stage['tail']:].lstrip()
        if not re.match(r'(?:MATCH|OPTIONAL\s+MATCH|WITH)\b', suffix, re.I):
            continue
        items = []
        for item in stage['items']:
            expr = item['expression'].replace('`', '').strip()
            if not re.fullmatch(name + r'(?:\.' + name + r')?', expr):
                break
            alias = item['alias'] or expr
            items.append((alias, expr))
        else:
            if items:
                signature = json.dumps(sorted(items), separators=(',', ':'))
                output.append({'signature': signature, 'items': items,
                               'keys': [alias for alias, _ in items],
                               'operator': 'DISTINCT',
                               'prefix': cypher[:stage['tail']].rstrip()})
    counts = Counter(x['signature'] for x in output)
    return [x for x in output if counts[x['signature']] == 1]


def stage_boundaries(cypher):
    """Simple DISTINCT and grouped WITH outputs before ORDER/LIMIT/WHERE.

    Keep upstream tails inside the prefix, but never use a later Top-N's output
    count for its input aggregate. Complex group expressions remain unsupported.
    The original aggregate expressions are retained in the counting query.
    """
    output = distinct_boundaries(cypher)
    name = r'[A-Za-z_][A-Za-z_0-9]*'
    for stage in query_stages(cypher):
        if stage['keyword'] != 'WITH' or stage['distinct']:
            continue
        items, aggregates = [], 0
        for item in stage['items']:
            expr = item['expression'].replace('`', '').strip()
            # Only an entire aggregate expression is recognized. Mixed scalar
            # and aggregate expressions must first be resolved by the binder.
            ts = tokens(item['expression'])
            simple_aggregate = (len(ts) >= 3 and ts[0]['text'].upper() in
                                ('COUNT', 'SUM', 'AVG', 'MIN', 'MAX', 'COLLECT') and
                                ts[1]['text'] == '(' and ts[-1]['text'] == ')' and
                                all(t['depth'] > 0 for t in ts[2:-1]))
            if simple_aggregate:
                aggregates += 1
            elif re.fullmatch(name + r'(?:\.' + name + r')?', expr):
                items.append((item['alias'] or expr, expr))
            else:
                break
        else:
            if aggregates:
                output.append({'signature': json.dumps(sorted(items), separators=(',', ':')),
                               'items': items, 'keys': [alias for alias, _ in items],
                               'logical_keys': [expr for _, expr in items],
                               'operator': 'AGGREGATE',
                               'prefix': cypher[:stage['tail']].rstrip()})
    counts = Counter((x['operator'], x['signature']) for x in output)
    return [x for x in output if counts[x['operator'], x['signature']] == 1]


def stage_identity(boundary, *, dataset_fingerprint, query_id, parameters,
                   parameter_types=None, schema_fingerprint=None):
    if not dataset_fingerprint or not query_id:
        raise ValueError('Stage statistics require a data snapshot and query identity')
    return {'dataset_fingerprint': dataset_fingerprint,
            'schema_fingerprint': schema_fingerprint,
            'query_id': query_id,
            'parameter_fingerprint': parameter_fingerprint(parameters, parameter_types),
            # Canonical tokens retain direction, predicates, literals, stages,
            # OPTIONAL and DISTINCT. Whitespace/backtick spelling is irrelevant.
            'prefix_fingerprint': fingerprint(signature(boundary['prefix'])),
            'operator': boundary.get('operator', 'DISTINCT'),
            'group_keys': sorted([list(item) for item in boundary['items']]),
            'ndv_semantics': 'distinct_values_including_null',
            'multiplicity': 'one_row_per_group',
            'null_semantics': 'cypher_grouping_and_optional_null_extension'}


def stage_profile(boundary, *, rows, ndv, dataset_fingerprint, query_id, parameters,
                  parameter_types=None, schema_fingerprint=None, engine_fingerprint=None):
    if type(rows) is not int or rows < 0 or set(ndv) != set(boundary['keys']):
        raise ValueError('Invalid exact stage cardinality')
    if any(type(value) is not int or not 0 <= value <= rows for value in ndv.values()):
        raise ValueError('Stage NDV must lie between zero and row count')
    identity = stage_identity(boundary, dataset_fingerprint=dataset_fingerprint,
                              query_id=query_id, parameters=parameters,
                              parameter_types=parameter_types, schema_fingerprint=schema_fingerprint)
    return {'profile_version': PROFILE_VERSION, 'identity': identity,
            'stage_id': fingerprint(identity), 'signature': boundary['signature'],
            'keys': boundary['keys'], 'logical_keys': boundary.get('logical_keys', boundary['keys']),
            'rows': rows, 'ndv': ndv,
            'collection': {'method': 'exact_count', 'complete': True, 'error': None,
                           'engine_fingerprint': engine_fingerprint}}


def matching_stage_profiles(cypher, stats):
    """Return (matched profiles, rejected reasons), never trust legacy aliases."""
    config = stats.selection_statistics
    query_id = getattr(stats, 'query_id', None)
    profiles = config.get('query_stage_cardinalities', {}).get(query_id, [])
    if not profiles:
        return [], []
    dataset = config.get('dataset_fingerprint')
    if not dataset or not query_id:
        return [], ['missing_stage_statistics_identity']
    identities = {}
    for boundary in stage_boundaries(cypher):
        identity = stage_identity(boundary, dataset_fingerprint=dataset, query_id=query_id,
                                  parameters=stats.parameter_values,
                                  parameter_types=query_parameter_types(config, query_id),
                                  schema_fingerprint=config.get('schema_fingerprint'))
        identities[fingerprint(identity)] = identity
    matches, rejected = {}, []
    ambiguous = set()
    for profile in profiles:
        sid = profile.get('stage_id')
        if (profile.get('profile_version') != PROFILE_VERSION or
                sid not in identities or profile.get('identity') != identities[sid]):
            rejected.append('stage_identity_mismatch')
            continue
        collection = profile.get('collection', {})
        rows, ndv = profile.get('rows'), profile.get('ndv', {})
        expected_keys = [key for key, _ in identities[sid]['group_keys']]
        logical_keys = ([expr for _, expr in identities[sid]['group_keys']]
                        if identities[sid]['operator'] == 'AGGREGATE' else expected_keys)
        if (collection.get('method') != 'exact_count' or collection.get('complete') is not True or
                collection.get('error') is not None or type(rows) is not int or rows < 0 or
                not isinstance(ndv, dict) or set(ndv) != set(expected_keys) or
                set(profile.get('keys', [])) != set(expected_keys) or
                sorted(profile.get('logical_keys', [])) != sorted(logical_keys) or
                any(type(n) is not int or not 0 <= n <= rows for n in ndv.values())):
            rejected.append('invalid_stage_count')
            continue
        if sid in matches and (rows != matches[sid]['rows'] or ndv != matches[sid]['ndv']):
            ambiguous.add(sid)
            rejected.append('conflicting_stage_counts')
        matches[sid] = profile
    return [p for sid, p in matches.items() if sid not in ambiguous], sorted(set(rejected))


def cardinality_query(boundary):
    columns = ['count(*) AS row_count']
    for i, key in enumerate(boundary['keys']):
        escaped = '.'.join('`' + s + '`' for s in key.split('.'))
        # COUNT(DISTINCT x) excludes NULL, whereas GROUP BY/DISTINCT retain
        # one NULL group. The profile is consumed as a grouping-domain NDV.
        columns.append(f'count(DISTINCT {escaped}) + '
                       f'CASE WHEN count(*) > count({escaped}) THEN 1 ELSE 0 END AS ndv_{i}')
    return boundary['prefix'] + '\nRETURN ' + ', '.join(columns)
