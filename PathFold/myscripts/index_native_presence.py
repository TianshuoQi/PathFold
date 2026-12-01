"""Prove when an existing value also identifies a materialized group.

The proof is structural and parameter/data independent. A keyed COUNT(*) or
COUNT of a graph binding introduced by a mandatory MATCH is positive exactly
when its group exists. Nullable scalar counts and arbitrary aggregates retain
the explicit Boolean. New attributes must start at zero; refills still need
the same reset protocol as Boolean-presence materializations.
"""
import hashlib


def count_presence(candidate):
    if (candidate.get('storage', {}).get('kind') not in ('vertex', 'edge')
            or candidate.get('kind') != 1 or not candidate.get('keys')
            or candidate.get('storage', {}).get('presence_encoding') == 'boolean'):
        return None
    # Lazy import: the renderer and estimator both use this shared proof.
    if __package__:
        from .rewrite_index_query import tokens, query_stages, signature
    else:
        from rewrite_index_query import tokens, query_stages, signature
    source = candidate.get('source_query', '').strip().rstrip(';')
    try:
        stages = query_stages(source)
        final = stages[-1]
        arity = len(candidate['keys'])
        if (final['keyword'] != 'RETURN' or source[final['tail']:].strip()
                or len(final['items']) != arity + len(candidate['columns'])):
            return None
        # Graph keys, rather than a constant projection, establish grouping.
        if any(len(signature(item['expression'])) != 1 or
               signature(item['expression'])[0][0] != 'name' for item in final['items'][:arity]):
            return None
        body = tokens(source[final['begin']:final['projection']])
        if not body or body[0]['normalized'] != ('keyword', 'MATCH'):
            return None
        if any(t['depth'] == 0 and t['normalized'][0] == 'keyword' and
               t['normalized'][1] not in ('MATCH', 'WHERE', 'AND', 'OR', 'NOT', 'IS', 'NULL', 'TRUE', 'FALSE',
                                          'CASE', 'WHEN', 'THEN', 'ELSE', 'END', 'IN') for t in body):
            return None
        # Only bindings declared in a mandatory pattern in this query stage.
        # Stop at WHERE; function parentheses must not count as graph patterns.
        bound, in_match = set(), False
        for i, t in enumerate(body[:-1]):
            if t['depth'] == 0 and t['normalized'][0] == 'keyword':
                if t['normalized'][1] == 'MATCH':
                    in_match = True
                elif t['normalized'][1] == 'WHERE':
                    in_match = False
            if (in_match and t['depth'] == 0 and t['text'] in ('(', '[')
                    and body[i + 1]['normalized'][0] == 'name'):
                bound.add(body[i + 1]['normalized'][1])
        for index, (column, item) in enumerate(zip(candidate['columns'], final['items'][arity:])):
            if column.get('type') != 'INT64':
                continue
            ts = tokens(item['expression'])
            if len(ts) not in (4, 5) or ts[0]['normalized'] != ('function', 'COUNT') or ts[1]['text'] != '(' or ts[-1]['text'] != ')':
                continue
            args = ts[2:-1]
            if len(args) == 2:
                if args[0]['normalized'] != ('keyword', 'DISTINCT'):
                    continue
                args = args[1:]
            arg = args[0]
            if arg['text'] == '*' or (arg['normalized'][0] == 'name' and arg['normalized'][1] in bound):
                return {'rule': 'positive_count_identifies_group_v1', 'column': index,
                        'default': 0, 'predicate': '> 0', 'expression': item['expression'],
                        'source_sha256': hashlib.sha256(source.encode()).hexdigest()}
    except (ValueError, KeyError, IndexError, TypeError):
        return None
    return None


def presence_condition(access, carrier):
    """Return a SQL truth test; reject accesses without a presence protocol."""
    quote = lambda value: '`' + value.replace('`', '``') + '`'
    prop = access.get('presence_property')
    if prop:
        return carrier + '.' + quote(prop) + ' = true'
    prop, proof = access.get('presence_count_property'), access.get('presence_proof', {})
    if (prop and proof.get('rule') == 'positive_count_identifies_group_v1'
            and proof.get('default') == 0):
        # A proved COUNT is nonnegative, including its absent-group default.
        # Use the same comparison as the compiler's COUNT-source statistics
        # contract. This normalization does not permit dropping the predicate:
        # grouped/OPTIONAL consumers and long products still require it.
        return carrier + '.' + quote(prop) + ' <> 0'
    raise ValueError('Native property read has no proved group-presence protocol')
