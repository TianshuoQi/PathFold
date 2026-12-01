"""Algebraic replacement of a two-hop count with a per-neighbor count FILL."""

import re

from .neo4j import tokenize
from .statements import parse_fill, strip_comments


IDENT = r'[A-Za-z_]\w*'
QUERY = re.compile(
    rf'MATCH\((?P<z>{IDENT}):(?P<person>{IDENT})\)-\[:(?P<interest>{IDENT})\]->'
    rf'\((?P<tagvar>{IDENT}):(?P<tag>{IDENT})\)'
    rf'WITH(?P=z),count\((?P=tagvar)\)AS(?P<count>{IDENT})'
    rf'MATCH\((?P<x>{IDENT}):(?P=person)\)-\[:(?P<knows>{IDENT})\]-'
    rf'\((?P<y>{IDENT}):(?P=person)\)-\[:(?P=knows)\]-\((?P=z)\)'
    rf'WHERE(?P=x)<>(?P=z)RETURNcoalesce\(sum\((?P=count)\),0\)AS(?P<output>{IDENT})',
    re.IGNORECASE,
)


def _compact(text):
    return ''.join(token.text for token in tokenize(strip_comments(text).rstrip(';')))


def rewrite(query, fills, primary_key):
    """Return (Cypher, index id) for the exact two-hop, self-excluding shape.

    For each first hop a--b, a per-b FILL supplies the sum of interest counts
    over b's neighbors. The original excludes the neighbor a. If there are k
    parallel a--b edges, its contribution is k * (total(b) - k * interest(a)).
    Grouping by a,b before this arithmetic preserves parallel-edge multiplicity.
    """
    match = QUERY.fullmatch(_compact(query))
    if match is None:
        return None
    names = match.groupdict()
    person, tag = names['person'], names['tag']
    knows, interest = names['knows'], names['interest']
    source = re.compile(
        rf'MATCH\((?P<owner>{IDENT}):{re.escape(person)}\)-\[:{re.escape(knows)}\]-'
        rf'\((?P<neighbor>{IDENT}):{re.escape(person)}\)-\[:{re.escape(interest)}\]->'
        rf'\((?P<item>{IDENT}):{re.escape(tag)}\)'
        rf'RETURN(?P=owner)\.(?P<key>{IDENT}),count\((?P=item)\)AS{IDENT}', re.IGNORECASE)
    matches = []
    for index_id, texts in fills.items():
        for text in texts:
            fill = parse_fill(text)
            if fill is None or fill.table.casefold() != person.casefold() or len(fill.columns) != 1:
                continue
            bound = source.fullmatch(_compact(fill.source))
            if bound is not None and primary_key(person, bound['key']):
                matches.append((index_id, fill.columns[0]))
    if len(matches) != 1:
        return None
    index_id, column = matches[0]
    output = names['output']
    text = (f'MATCH (cico_a:{person}) '
            f'OPTIONAL MATCH (cico_a)-[cico_interest:{interest}]->(cico_t:{tag}) '
            'WITH cico_a, count(cico_t) AS cico_self_count '
            f'MATCH (cico_a)-[cico_edge:{knows}]-(cico_b:{person}) '
            'WITH cico_a, cico_b, cico_self_count, count(cico_edge) AS cico_pairs, '
            f'max(coalesce(cico_b.{column}, 0)) AS cico_total '
            'RETURN CASE WHEN count(*) = 0 THEN 0 ELSE '
            'sum(cico_pairs * (cico_total - cico_pairs * cico_self_count)) '
            f'END AS `{output}`')
    return text, index_id
