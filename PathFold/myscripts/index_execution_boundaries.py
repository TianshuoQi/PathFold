"""Preserve generated mandatory MATCH boundaries through normal preparation."""
from .rewrite_index_query import tokens, top_keyword


def preserve_match_boundaries(cypher):
    """Insert bag-preserving identity projections between mandatory MATCHes.

    Existing WITH/RETURN, OPTIONAL MATCH, and UNWIND reset the rule. WHERE
    remains attached to its original clause. No binding, DISTINCT, ordering,
    limit, or predicate is introduced or removed. This controls planning scope;
    it is not a materialized-view or a parameter-specific execution hint.
    """
    ts = tokens(cypher)
    boundaries = []
    seen = False
    for i, token in enumerate(ts):
        if top_keyword(ts, i, {'WITH', 'RETURN', 'UNWIND', 'OPTIONAL'}):
            seen = False
        if not top_keyword(ts, i, {'MATCH'}):
            continue
        if i and ts[i-1]['text'].upper() == 'OPTIONAL':
            seen = False
            continue
        if seen:
            boundaries.append(token['begin'])
        seen = True
    result, start = [], 0
    for offset in boundaries:
        result.extend((cypher[start:offset], 'WITH *\n'))
        start = offset
    result.append(cypher[start:])
    return ''.join(result)
