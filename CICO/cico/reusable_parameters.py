"""Keep runtime parameters in verified rewrites when their use is unchanged."""

import re

from .middleware import internal_literal
from .neo4j import tokenize
from .statements import parse_fill, strip_comments


def _compact(text):
    return ''.join(token.text for token in tokenize(strip_comments(text)))


def _parameter_count(text, name):
    return sum(token.kind == 'param' and token.text == '$' + name for token in tokenize(text))


def _value_in_fill(fills, indexes, value):
    literal = internal_literal(value)
    for index_id in indexes:
        if index_id not in fills:
            return True
        for text in fills.get(index_id, ()):
            fill = parse_fill(text)
            if fill and any(t.text == literal for t in tokenize(fill.source)):
                return True
    return False


def _key_filtered_by_fill(fills, indexes, key):
    """A key-specific materialization cannot serve another key value."""
    for index_id in indexes:
        for text in fills[index_id]:
            fill = parse_fill(text)
            if fill is None:
                return True
            tokens = tokenize(fill.source)
            before_return = tokens[:next((i for i, token in enumerate(tokens)
                                          if token.kind == 'ident' and token.upper == 'RETURN'), len(tokens))]
            if any(token.text == '.' and i + 1 < len(before_return)
                   and before_return[i + 1].text.casefold() == key.casefold()
                   for i, token in enumerate(before_return)):
                return True
            if any(token.text.casefold() == key.casefold() and i + 1 < len(before_return)
                   and before_return[i + 1].text == ':' and i > 0
                   and before_return[i - 1].text in ('{', ',')
                   for i, token in enumerate(before_return)):
                return True
    return False


def restore_duration(original, output, name, value, fills, indexes):
    """Restore a Neo4j hours map that survived index substitution unchanged."""
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        return None
    source = _compact(original)
    if _parameter_count(source, name) != 1 or f'duration({{hours:${name}}})' not in source:
        return None
    if _value_in_fill(fills, indexes, value):
        return None
    if any(re.search(r'\b(?:duration|interval)\s*\(', text, re.I)
           for index_id in indexes for text in fills[index_id]):
        return None
    literal = f"duration('PT{value}H')"
    if output.count(literal) != 1:
        return None
    return output.replace(literal, f'duration({{hours: ${name}}})')


def restore_node_key(original, output, name, value, fills, indexes, primary_key):
    """Restore a node-key selector when the selected FILLs do not fix its value."""
    if not isinstance(value, int) or isinstance(value, bool):
        return None
    source = _compact(original)
    maps = list(re.finditer(rf'\((?:[A-Za-z_]\w*)?:(?P<label>[A-Za-z_]\w*)'
                           rf'\{{(?P<key>[A-Za-z_]\w*):\${re.escape(name)}\}}\)', source))
    if not maps or _parameter_count(source, name) != len(maps):
        return None
    label, key = maps[0]['label'], maps[0]['key']
    if any(m['label'] != label or m['key'] != key for m in maps) or not primary_key(label, key):
        return None
    if _value_in_fill(fills, indexes, value):
        return None
    if _key_filtered_by_fill(fills, indexes, key):
        return None
    labelled = set(re.findall(rf'\(([A-Za-z_]\w*):{re.escape(label)}\)', output))
    literal = internal_literal(value)
    equality = re.compile(rf'\b(?P<var>[A-Za-z_]\w*)\.{re.escape(key)}\s*=\s*{re.escape(literal)}\b')
    matches = list(equality.finditer(output))
    if not matches or any(m['var'] not in labelled for m in matches):
        return None
    # The literal must occur only in these key selectors; a value used in a
    # residual threshold or projection cannot be lifted by this rule.
    if sum(t.text == literal for t in tokenize(output)) != len(matches):
        return None
    return equality.sub(lambda m: f"{m['var']}.{key} = ${name}", output)
