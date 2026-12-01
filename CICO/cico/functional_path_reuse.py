"""Reuse an endpoint of a mandatory functional path across WITH DISTINCT."""
import re

from .neo4j import tokenize
from .queryparts import split_parts
from .statements import strip_comments

_NAME = r'[A-Za-z_]\w*'
_NODE = re.compile(rf'\(({_NAME})?:({_NAME})\)')
_REVERSE_EDGE = re.compile(rf'<-\[:({_NAME})\]-')
_PROJECTION = re.compile(rf'WITH\s+DISTINCT\s+({_NAME})\s*,\s*({_NAME})\.({_NAME})\s+AS\s+({_NAME})\s*$', re.I)
_EDGE = re.compile(rf'\(({_NAME})(?::({_NAME}))?\)-\[({_NAME})?:({_NAME})\]->\(({_NAME})(?::({_NAME}))?\)')


def _functional(schema, relationship, source_label, destination_label):
    kind, table = schema.table(relationship)
    if kind != 'REL' or table is None:
        return False
    pairs = table.get('vertex_type_pair_relations') or []
    return len(pairs) == 1 and (
        pairs[0]['source_vertex'].upper(), pairs[0]['destination_vertex'].upper(), pairs[0]['relation']
    ) == (source_label.upper(), destination_label.upper(), 'MANY_TO_ONE')


def reuse(text, schema):
    """Carry the endpoint and remove an identical two-hop mandatory relookup.

    Every edge of the path is a function of its source on the target schema.
    The first MATCH proves the path exists, and the carried starting node
    determines its endpoint, so carrying that node adds no DISTINCT groups.
    The second lookup is exactly one witness for each such row. Its private
    intermediate node and relationships are unobserved.
    """
    parts = split_parts(strip_comments(text))
    if not parts or len(parts) < 2:
        return None
    for i, (first, second) in enumerate(zip(parts, parts[1:])):
        projection = _PROJECTION.search(first)
        start = re.match(r'\s*MATCH\s+', first, re.I)
        second_start = re.match(r'\s*MATCH\s+', second, re.I)
        if not (projection and start and second_start):
            continue
        root, endpoint, _, alias = projection.groups()
        if len({root, endpoint, alias}) != 3:
            continue
        node = _NODE.match(first, start.end())
        chain = []
        while node:
            edge = _REVERSE_EDGE.match(first, node.end())
            next_node = _NODE.match(first, edge.end()) if edge else None
            if not next_node:
                break
            chain.append((next_node.group(1), next_node.group(2), edge.group(1), node.group(1), node.group(2)))
            node = next_node
        for inner, outer in zip(chain, chain[1:]):
            # Surface order of the reversed chain is endpoint <- middle <- root.
            _, middle_label, middle_to_end, end_name, end_label = inner
            root_name, root_label, root_to_middle, _, _ = outer
            if root_name == root and end_name == endpoint and all((
                _functional(schema, root_to_middle, root_label, middle_label),
                _functional(schema, middle_to_end, middle_label, end_label),
            )):
                break
        else:
            continue

        # Only operate on the initial MATCH's fixed relationship components.
        # A comma outside those components terminates the supported shape.
        matches, offset = [], second_start.end()
        while (match := _EDGE.match(second, offset)) is not None:
            matches.append(match)
            separator = re.match(r'\s*,\s*', second[match.end():])
            if not separator:
                break
            offset = match.end() + separator.end()
        if len(matches) != 3 or re.match(r'\s*,', second[matches[-1].end():]):
            continue
        idents = [t.text.strip('`') for t in tokenize(' '.join(parts[i + 1:]))
                  if t.kind in ('ident', 'quoted')]
        by_type = {m[4]: m for m in matches}
        if len(by_type) != 3 or root_to_middle == middle_to_end:
            continue
        first_edge = by_type.pop(root_to_middle, None)
        other_edge = by_type.pop(middle_to_end, None)
        if first_edge is None or other_edge is None:
            continue
        carrier = next(iter(by_type.values()))
        src, src_label, edge1, _, middle, first_middle_label = first_edge.groups()
        src_middle, second_middle_label, edge2, _, old_endpoint, old_end_label = other_edge.groups()
        if (src != root or src_label not in (None, root_label) or middle != src_middle or middle in (root, endpoint)
                or first_middle_label not in (None, middle_label) or second_middle_label not in (None, middle_label)
                or old_end_label != end_label or old_endpoint in (root, endpoint, middle)
                or carrier[1] != root or carrier[2] not in (None, root_label) or carrier[5] != old_endpoint
                or carrier[6] not in (None, end_label)):
            continue
        # Do not introduce a live name or change an observed variable.
        if (idents.count(middle) != 2 or idents.count(old_endpoint) != 2 or endpoint in idents
                or any(edge and idents.count(edge) != 1 for edge in (edge1, edge2))):
            continue
        tail = second[matches[-1].end():]
        if not re.match(r'\s+(?:WITH|RETURN)\b', tail, re.I):
            continue
        kept = carrier[0][:carrier.start(5) - carrier.start()] + endpoint + carrier[0][carrier.end(5) - carrier.start():]
        parts[i] = first.rstrip() + ', ' + endpoint
        parts[i + 1] = second[:second_start.end()] + kept + tail
        return ' '.join(parts), [root_to_middle, middle_to_end]
    return None
