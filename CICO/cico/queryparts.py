"""QueryPart scope (wiki: "QueryPart binding and index definitions",
"Semantic equivalence theorem of QueryPart index rewriting and its Lean formalization").

A query is a chain of QueryParts split at top-level `WITH` (the last part
ends with `RETURN`).  Part i reads the binding B_{i-1} = (S_{i-1}, L_{i-1})
projected by part i-1; Theorem 1 states the rewrite of one part is
equivalent for *every* input binding B.  Rewriting each part on its own and
splicing the rewritten text back therefore preserves the whole query:
B_i = C_i(M_{P_i}(B_{i-1})) = C'_i(M'_i(B_{i-1})) for every i.

To decide the rewrite of part i with nothing but S_{i-1} (the theorem's
setting), the middleware compiles a *probe*:

    <stub binding S_{i-1}>  <part i>  RETURN <outputs of part i>

The stub only binds variables of the right types and labels (node columns
by a label match, node lists by collect, scalars by typed parameters); it
carries no information about L_{i-1} (its WITH ends in `SKIP 0`, an identity
that keeps it a separate QueryPart).  Nothing outside part i is printed
back: the stub and the trailing RETURN must come back unchanged.
"""
import re
from itertools import takewhile

from .errors import Unsupported

CLAUSE_STARTS = {'MATCH', 'OPTIONAL', 'UNWIND', 'WITH', 'RETURN', 'CALL', 'UNION', 'CREATE', 'MERGE',
                 'SET', 'DELETE', 'DETACH', 'REMOVE', 'FOREACH', 'LOAD'}
PROJECTION_TAIL = {'ORDER', 'SKIP', 'LIMIT', 'WHERE'}


def _tok():
    from .neo4j import tokenize, render
    return tokenize, render


def _top_level(tokens):
    """[(index, upper keyword)] of top-level clause keywords."""
    out, depth = [], 0
    for i, t in enumerate(tokens):
        if t.text in ('(', '[', '{'):
            depth += 1
        elif t.text in (')', ']', '}'):
            depth -= 1
        elif depth == 0 and t.kind == 'ident' and t.upper in CLAUSE_STARTS:
            if t.upper == 'MATCH' and out and out[-1][1] == 'OPTIONAL' and out[-1][0] == i - 1:
                continue
            if i > 0 and (tokens[i - 1].text == '.' or
                          (t.upper == 'WITH' and tokens[i - 1].kind == 'ident' and
                           tokens[i - 1].upper in ('STARTS', 'ENDS'))):
                continue
            out.append((i, t.upper))
    return out


def split_union(text):
    """`q1 UNION [ALL] q2 ...` -> ([branch texts], [separator texts]), or None
    without a top-level UNION.  Each branch is a query on its own: rewriting
    the branches separately and joining them with the same separators keeps
    the statement's meaning (its result is the union of the branch results)."""
    tokenize, render = _tok()
    tokens = tokenize(text.strip().rstrip(';'))
    cuts = [i for i, w in _top_level(tokens) if w == 'UNION']
    if not cuts:
        return None
    branches, separators, start = [], [], 0
    for i in cuts:
        end = i + 2 if i + 1 < len(tokens) and tokens[i + 1].kind == 'ident' and tokens[i + 1].upper == 'ALL' else i + 1
        branches.append(render(tokens[start:i]).strip())
        separators.append(' '.join(t.text.upper() for t in tokens[i:end]))
        start = end
    branches.append(render(tokens[start:]).strip())
    if not all(branches):
        return None
    return branches, separators


def split_parts(text):
    """Source text -> [part text] (comments must already be stripped), or
    None when the statement is outside the supported shape (UNION, CALL,
    writes, `WITH *`)."""
    tokenize, render = _tok()
    tokens = tokenize(text.strip().rstrip(';'))
    if not tokens:
        return None
    clauses = _top_level(tokens)
    words = {w for _, w in clauses}
    if words & {'UNION', 'CREATE', 'MERGE', 'SET', 'DELETE', 'DETACH', 'REMOVE', 'FOREACH', 'LOAD'}:
        return None
    if not clauses or clauses[0][0] != 0 or clauses[-1][1] == 'WITH':
        return None
    parts, start = [], 0
    for k, (i, word) in enumerate(clauses):
        if word not in ('WITH', 'RETURN'):
            continue
        end = clauses[k + 1][0] if k + 1 < len(clauses) else len(tokens)
        if i + 1 < len(tokens) and tokens[i + 1].text == '*':
            return None
        parts.append(render(tokens[start:end]))
        start = end
    if start != len(tokens):
        return None
    return parts


WRITE_CLAUSES = {'CREATE', 'MERGE', 'SET', 'DELETE', 'DETACH', 'REMOVE', 'FOREACH'}


def split_write_prefix(text):
    """Write statement -> (read prefix, write tail, outputs of the prefix's
    last WITH), or None.

    The prefix ends with the last top-level WITH before the first write
    clause; every QueryPart before that point only reads.  The write tail is
    the QueryPart holding the write (it may read again, e.g. MATCH ... SET).
    Theorem 1 holds for every input binding, so rewriting the read QueryParts
    of the prefix preserves the bag of rows handed to the write tail, and the
    unchanged tail performs the same writes.  (A write whose effect depends
    on the unspecified order of its input rows has no defined result to
    preserve in the first place.)"""
    tokenize, render = _tok()
    tokens = tokenize(text.strip().rstrip(';'))
    if not tokens:
        return None
    clauses = _top_level(tokens)
    if not clauses or clauses[0][0] != 0:
        return None
    words = [w for _, w in clauses]
    if 'UNION' in words or 'LOAD' in words or 'CALL' in words:
        return None
    first_write = next((k for k, w in enumerate(words) if w in WRITE_CLAUSES), None)
    if first_write is None:
        return None
    last_with = next((k for k in range(first_write - 1, -1, -1) if words[k] == 'WITH'), None)
    if last_with is None or last_with + 1 >= len(clauses):
        return None
    if any(w in WRITE_CLAUSES for w in words[:last_with]):
        return None
    with_start, end = clauses[last_with][0], clauses[last_with + 1][0]
    if with_start + 1 < len(tokens) and tokens[with_start + 1].text == '*':
        return None
    outputs = projection_outputs(render(tokens[with_start:end]))
    if not outputs:
        return None
    return render(tokens[:end]), render(tokens[end:]), outputs


def match_relationship_heads(text):
    """Yield relationship tokens before properties and predicates in outer MATCH clauses."""
    from .syntax import closing

    tokenize, _ = _tok()
    tokens = tokenize(text)
    clauses = _top_level(tokens) + [(len(tokens), '')]
    for (start, word), (stop, _) in zip(clauses, clauses[1:]):
        if word not in ('MATCH', 'OPTIONAL'):
            continue
        i = start + 1
        while i < stop:
            token = tokens[i]
            if token.kind == 'ident' and token.upper == 'WHERE':
                break
            if token.kind != 'punct' or token.text not in ('(', '[', '{'):
                i += 1
                continue
            end = closing(tokens, i)
            if (token.text == '[' and tokens[i - 1].text in ('-', '<-')
                    and end + 1 < stop and tokens[end + 1].text in ('-', '->')):
                yield list(takewhile(lambda item: item.text not in ('{', '(') and item.upper != 'WHERE',
                                     tokens[i + 1:end]))
            i = end + 1


def recursive_match_count(text):
    return sum(any(t.kind == 'punct' and t.text == '*' for t in head)
               for head in match_relationship_heads(text))


def has_relationship_type_union(text):
    return any(any(t.kind == 'punct' and t.text == '|' for t in head)
               for head in match_relationship_heads(text))


def has_match(part):
    tokenize, _ = _tok()
    return any(w == 'MATCH' or w == 'OPTIONAL' for _, w in _top_level(tokenize(part)))


def projection_outputs(part):
    """Output column names of the part's final WITH/RETURN, or None."""
    tokenize, _ = _tok()
    tokens = tokenize(part)
    clauses = _top_level(tokens)
    if not clauses or clauses[-1][1] not in ('WITH', 'RETURN'):
        return None
    i = clauses[-1][0] + 1
    if i < len(tokens) and tokens[i].upper == 'DISTINCT':
        i += 1
    items, current, depth = [], [], 0
    while i < len(tokens):
        t = tokens[i]
        if t.text in ('(', '[', '{'):
            depth += 1
        elif t.text in (')', ']', '}'):
            depth -= 1
        if depth == 0 and t.kind == 'ident' and t.upper in PROJECTION_TAIL:
            break
        if depth == 0 and t.text == ',':
            items.append(current)
            current = []
        else:
            current.append(t)
        i += 1
    items.append(current)
    names = []
    for item in items:
        if len(item) >= 3 and item[-2].upper == 'AS' and item[-1].kind in ('ident', 'quoted'):
            names.append(item[-1].text)
        elif len(item) == 1 and item[0].kind in ('ident', 'quoted'):
            names.append(item[0].text)
        else:
            return None
    return names


_NODE = re.compile(r'NODE\(LABELS\(([^()]*)\)\)(\[\])?$')
_SCALAR = re.compile(r'(BOOL|INT64|INT32|INT16|INT8|UINT64|UINT32|DOUBLE|FLOAT|STRING|DATE|TIMESTAMP|INTERVAL)'
                     r'(\[\])?$')


def stub(columns, dialect, names, reserved=()):
    """Source-dialect text binding the input schema S_{i-1}, and the types
    of the parameters it uses.  `columns` are the engine's [[name, type]] of
    the bound prefix; `names` the source spellings of the same columns."""
    if len(columns) != len(names):
        raise Unsupported('prefix columns')
    names = [n[1:-1].replace('``', '`') if n.startswith('`') else n for n in names]
    taken = set(names) | set(reserved)

    def fresh(base):
        while base in taken:
            base += '_'
        taken.add(base)
        return base

    nodes, lists, scalars, types = [], [], [], {}
    for (bound_name, type_text), name in zip(columns, names):
        node = _NODE.match(type_text)
        if node:
            tables = [t for t in node.group(1).split(',') if t]
            if not tables:
                raise Unsupported(f'input column {name} without labels')
            if node.group(2):
                helper = fresh(f'cico_in_{len(lists)}')
                lists.append((name, f'({dialect.node_pattern(helper, tables)})', helper))
            else:
                nodes.append((name, f'({dialect.node_pattern(name, tables)})'))
            continue
        if _SCALAR.match(type_text):
            parameter = fresh(f'cico_in_{name}')
            types[parameter] = type_text
            scalars.append((name, parameter))
            continue
        raise Unsupported(f'input column {name} of type {type_text}')
    patterns = [p for _, p in nodes] + [p for _, p, _ in lists]
    items = [dialect.ident(n) for n, _ in nodes] + \
        [f'collect({dialect.ident(h)}) AS {dialect.ident(n)}' for n, _, h in lists] + \
        [f'${dialect.ident(p)} AS {dialect.ident(n)}' for n, p in scalars]
    if not items:
        raise Unsupported('empty input schema')
    head = f"MATCH {', '.join(patterns)} " if patterns else ''
    # SKIP 0 is the identity on any binding multiset; it keeps the stub a
    # separate QueryPart (with a plain WITH, RewriterV4 merges it into part i
    # and, for OPTIONAL MATCH + count, returns a malformed statement).
    return f"{head}WITH {', '.join(items)} SKIP 0", types


def mandatory_node_labels(part, name):
    """Labels every row of QueryPart `part` gives node variable `name`: the
    labels written on it in a node pattern of a mandatory MATCH of this part
    (a filter on every row), provided the part ends by projecting `name`
    unchanged and binds no other value under that name.  [] when unknown."""
    from .syntax import split_top
    tokenize, render = _tok()
    tokens = tokenize(part)
    rebinds = [k for k, t in enumerate(tokens)
               if t.kind == 'ident' and t.upper == 'AS' and k + 1 < len(tokens) and tokens[k + 1].text == name]
    clauses = _top_level(tokens)
    if not clauses or clauses[-1][1] != 'WITH':
        return []
    pos = clauses[-1][0]
    items = [render(item).strip() for item in split_top(tokens[pos + 1 + (tokens[pos + 1].upper == 'DISTINCT'):])]
    if name not in items:
        return []
    labels = []
    for k, (start, word) in enumerate(clauses):
        if word != 'MATCH':
            continue
        end = clauses[k + 1][0] if k + 1 < len(clauses) else len(tokens)
        depth = 0
        for j in range(start + 1, end):
            t = tokens[j]
            if depth == 0 and t.kind == 'ident' and t.upper == 'WHERE':
                break
            if t.text == '(' and depth == 0 and j + 2 < end and tokens[j + 1].text == name \
                    and tokens[j + 2].text == ':':
                m = j + 2
                while m + 1 < end and tokens[m].text == ':' and tokens[m + 1].kind in ('ident', 'quoted'):
                    if all(r < j for r in rebinds):    # the value filtered is the one projected
                        labels.append(tokens[m + 1].text.strip('`'))
                    m += 2
            depth += t.text in ('(', '[', '{')
            depth -= t.text in (')', ']', '}')
    return labels


def _typing_only(tokens):
    """Simplifications that keep every column type (used for type probes
    only, never printed): drop the predicate of each top-level WHERE (a row
    filter), and read a list slice `x[a..b]` as x (same list type).
    Returns (tokens, changed)."""
    out, depth, i, changed = [], 0, 0, False
    stops = CLAUSE_STARTS | PROJECTION_TAIL - {'WHERE'}
    while i < len(tokens):
        t = tokens[i]
        if depth == 0 and t.kind == 'ident' and t.upper == 'WHERE' and not (i and tokens[i - 1].text == '.'):
            j, level = i + 1, 0
            while j < len(tokens):
                u = tokens[j]
                level += u.text in ('(', '[', '{')
                level -= u.text in (')', ']', '}')
                if level == 0 and u.kind == 'ident' and u.upper in stops and tokens[j - 1].text != '.':
                    break
                j += 1
            i, changed = j, True
            continue
        if t.text == '[' and out and (out[-1].text in (')', ']') or out[-1].kind in ('ident', 'quoted')) \
                and out[-1].text not in ('-', '<-'):
            j, level, slice_ = i, 0, False
            while j < len(tokens):
                level += tokens[j].text == '['
                level -= tokens[j].text == ']'
                if level == 1 and tokens[j].text == '..':
                    slice_ = True
                if level == 0:
                    break
                j += 1
            if slice_ and j < len(tokens):
                i, changed = j + 1, True
                continue
        depth += t.text in ('(', '[', '{')
        depth -= t.text in (')', ']', '}')
        out.append(t)
        i += 1
    return out, changed


def type_probe_prefix(text, frontend, dialect, bind_columns):
    """Infer types across declared opaque procedures, never their row values.

    Procedure contracts live in the profile. A reachable-node output requires
    a literal relationship filter closed over the bound seed's label domain.
    The compiler supplies seed types with lexical scope; source spellings and
    benchmark identities play no role. This probe must never be printed back.
    """
    from .normalize import call_args
    tokenize, render = _tok()
    tokens = tokenize(text)
    changed, edits, i = False, [], 0
    tokens, changed = _typing_only(tokens)
    # An identity list filter preserves element types, regardless of its
    # predicate's result. Keep the actual filter unchanged in the real query.
    while i + 3 < len(tokens):
        if tokens[i].text != '[' or tokens[i + 1].kind != 'ident' or tokens[i + 2].upper != 'IN':
            i += 1
            continue
        level, end = 1, i + 1
        while end < len(tokens) and level:
            level += tokens[end].text == '['
            level -= tokens[end].text == ']'
            end += 1
        if level:
            raise Unsupported('unclosed list filter')
        body = tokens[i + 3:end - 1]
        if not body or body[0].kind != 'ident' or len(body) < 3 or body[1].upper != 'WHERE':
            raise Unsupported('list filter type unavailable')
        bars = [j for j, t in enumerate(body) if t.text == '|']
        if bars and (len(bars) != 1 or bars[0] != len(body) - 2 or body[-1].text != tokens[i + 1].text):
            raise Unsupported('list projection changes element type')
        edits.append((i, end, [body[0]]))
        changed, i = True, end
    for lo, hi, replacement in reversed(edits):
        tokens[lo:hi] = replacement

    # A graph-count expression has a known scalar type even when the backend
    # cannot execute its list comprehension. Only a TYPE probe may replace
    # its value; the actual expression remains untouched unless separately
    # rewritten by scalar_subqueries with its interface checks.
    from .scalar_subqueries import regions
    scalar_edits = []
    clauses = _top_level(tokens)
    for k, (pos, word) in enumerate(clauses):
        if word not in ('WITH', 'RETURN'):
            continue
        end = clauses[k + 1][0] if k + 1 < len(clauses) else len(tokens)
        for region in regions(tokens, pos + 1, end):
            value = 'CAST(false AS BOOL)' if region.exists else 'CAST(0 AS INT64)'
            scalar_edits.append((region.start, region.end, tokenize(' ' + value + ' ')))
    for lo, hi, replacement in reversed(scalar_edits):
        tokens[lo:hi] = replacement
        changed = True

    i = 0
    while i < len(tokens):
        if tokens[i].upper != 'CALL' or tokens[i].kind != 'ident':
            i += 1
            continue
        start = i
        opening = next((j for j in range(i + 1, len(tokens)) if tokens[j].text in ('(', '{')), None)
        name = ''.join(t.text.strip('`') for t in tokens[i + 1:opening]).lower() if opening else ''
        contract = frontend.procedure_types.get(name)
        if not contract or opening is None or tokens[opening].text != '(':
            raise Unsupported('opaque procedure output type unavailable')
        end, args = call_args(tokens, opening)
        if len(args) != contract.get('arity'):
            raise Unsupported('procedure argument count does not match its type contract')
        config_index = contract.get('config_argument')
        if not isinstance(config_index, int) or not 0 <= config_index < len(args):
            raise Unsupported('procedure configuration contract unavailable')
        config = args[config_index]
        if not config or config[0].text != '{' or config[-1].text != '}':
            raise Unsupported('procedure configuration must be a literal map')
        items, current, depth = [], [], 0
        for token in config[1:-1]:
            depth += token.text in ('(', '[', '{')
            depth -= token.text in (')', ']', '}')
            if token.text == ',' and depth == 0:
                items.append(current); current = []
            else:
                current.append(token)
        if current:
            items.append(current)
        options = {}
        for item in items:
            if len(item) < 3 or item[1].text != ':' or item[0].kind != 'ident' or item[0].text in options:
                raise Unsupported('procedure configuration shape')
            options[item[0].text] = item[2:]
        if set(options) - set(contract.get('type_preserving_options', [])):
            raise Unsupported('procedure option output type unavailable')
        if end >= len(tokens) or tokens[end].upper != 'YIELD':
            raise Unsupported('procedure YIELD type unavailable')
        stop, patterns = end + 1, []
        while stop < len(tokens):
            field = tokens[stop].text.strip('`')
            rule = contract.get('outputs', {}).get(field)
            if not rule or rule.get('kind') != 'reachable_node':
                raise Unsupported('procedure output lacks a supported type contract')
            seed_index = rule.get('seed_argument')
            if not isinstance(seed_index, int) or not 0 <= seed_index < len(args):
                raise Unsupported('procedure seed argument contract')
            # Bind only the already-normalized prefix, so aliases, WITH scope,
            # and previous declared procedures are handled by the real binder.
            seed_query = render(tokens[:start]) + ' RETURN ' + render(args[seed_index])
            columns = bind_columns(seed_query)
            seed_type = _NODE.fullmatch(columns[0][1]) if len(columns) == 1 else None
            if not seed_type or seed_type.group(2):
                raise Unsupported('procedure seed must be one bound node')
            labels = {t for t in seed_type.group(1).split(',') if t}
            label_keys = {label.upper() for label in labels}
            relation = options.get(rule.get('relationship_option'), [])
            if len(relation) != 1 or relation[0].kind != 'string':
                raise Unsupported('procedure relationship type unavailable')
            relation = relation[0].text[1:-1]
            if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', relation):
                raise Unsupported('procedure relationship filter type unavailable')
            pairs = set()
            for rel in frontend.rels.get(relation, [relation]):
                pairs.update(frontend.rel_pairs.get(rel.upper(), set()))
            if not labels or not pairs or any(src not in label_keys or dst not in label_keys for src, dst in pairs):
                raise Unsupported('procedure traversal is not closed over seed labels')
            output, stop = tokens[stop].text, stop + 1
            if stop + 1 < len(tokens) and tokens[stop].upper == 'AS':
                output, stop = tokens[stop + 1].text, stop + 2
            patterns.append('(' + dialect.node_pattern(output, sorted(labels)) + ')')
            if stop >= len(tokens) or tokens[stop].text != ',':
                break
            stop += 1
        if not patterns:
            raise Unsupported('procedure YIELD columns unavailable')
        replacement = tokenize(' OPTIONAL MATCH ' + ', '.join(patterns) + ' ')
        tokens[start:stop] = replacement
        changed, i = True, start + len(replacement)
    # List concatenation preserves element types. Bind ALL operands against
    # the actual preceding scope and require the exact same list type. Do
    # not guess types, drop duplicates, or print this replacement as a query.
    from .syntax import split_top
    while True:
        replaced = False
        clauses = _top_level(tokens)
        for k, (pos, word) in enumerate(clauses):
            if word not in ('WITH', 'RETURN'):
                continue
            end = clauses[k + 1][0] if k + 1 < len(clauses) else len(tokens)
            projection_end = end
            level = 0
            for j in range(pos + 1, end):
                level += tokens[j].text in ('(', '[', '{')
                level -= tokens[j].text in (')', ']', '}')
                if level == 0 and tokens[j].upper in PROJECTION_TAIL:
                    projection_end = j
                    break
            offset = pos + 1 + (tokens[pos + 1].upper == 'DISTINCT')
            for item in split_top(tokens[offset:projection_end]):
                expression = item[:-2] if len(item) > 2 and item[-2].upper == 'AS' else item
                operands = split_top(expression, '+')
                if len(operands) < 2:
                    offset += len(item) + 1
                    continue
                try:
                    probe = render(tokens[:pos]) + ' RETURN ' + ', '.join(
                        render(o) + ' AS cico_type_' + str(n) for n, o in enumerate(operands))
                    columns = bind_columns(probe)
                except Exception as error:
                    # Preserve internal/compiler errors rather than claiming a
                    # type fact. Known unsupported operands simply stay opaque.
                    from .engine import EngineError
                    if not isinstance(error, (Unsupported, EngineError)):
                        raise
                    if isinstance(error, EngineError):
                        from .middleware import neug_rejects
                        if not neug_rejects(error):
                            raise
                    offset += len(item) + 1
                    continue
                types = [t for _, t in columns]
                if types and len(types) == len(operands) and types[0].endswith('[]') and len(set(types)) == 1:
                    tokens[offset:offset + len(expression)] = operands[0]
                    changed, replaced = True, True
                    break
                offset += len(item) + 1
            if replaced:
                break
        if not replaced:
            break
    if not changed:
        raise Unsupported('no declared opaque type prefix')
    return render(tokens)


def _compact_token_spacing(text):
    tokenize, render = _tok()
    tokens = tokenize(text)
    for token in tokens:
        token.ws = ' ' if token.ws else ''
    return render(tokens).strip()


def rescan_after_max(text):
    """Replace a collected one-node scan consumed only by an arg-max filter.

    The first pass computes the same maximum over the same filtered rows.
    Repeating the scan emits each tied row once and leaves NULL and empty
    inputs with the same result as the UNWIND followed by equality.
    """
    ident = r'[A-Za-z_]\w*'
    node = r'(?P<node>' + ident + r')'
    property_ref = rf'(?P=node)\.{ident}'
    value = (rf'(?:{property_ref}|CASE WHEN \({property_ref} IS NOT NULL\) '
             rf'THEN {property_ref} ELSE (?:toFloat\(0\)|0) END)')
    pattern = (
        rf'^MATCH \({node}:(?P<label>{ident})\) '
        rf'WHERE (?P<filter>\({property_ref} > 0\)) '
        rf'WITH (?P=node), (?P<value>{value}) AS (?P<score>{ident}) '
        rf'WITH collect\(\{{(?P<item>{ident}): (?P=node), (?P<measure>{ident}): (?P=score)\}}\) '
        rf'AS (?P<bag>{ident}), max\((?P=score)\) AS (?P<maximum>{ident}) '
        rf'UNWIND (?P=bag) AS (?P<row>{ident}) '
        rf'WITH (?P=row)\.(?P=item) AS (?P<selected>{ident}), (?P=row)\.(?P=measure) AS (?P=score), '
        rf'(?P=maximum) WHERE (?P=score) = (?P=maximum) (?P<tail>RETURN .+)$'
    )
    match = re.fullmatch(pattern, _compact_token_spacing(text))
    if match is None:
        return None
    parts = match.groupdict()
    if len({parts[key] for key in ('node', 'selected', 'score', 'maximum')}) != 4:
        return None
    replace_node = lambda value: re.sub(rf'\b{parts["node"]}\.', parts['selected'] + '.', value)
    return (f'MATCH ({parts["node"]}:{parts["label"]}) WHERE {parts["filter"]} '
            f'WITH max({parts["value"]}) AS {parts["maximum"]} '
            f'MATCH ({parts["selected"]}:{parts["label"]}) WHERE {replace_node(parts["filter"])} '
            f'WITH {parts["selected"]}, {replace_node(parts["value"])} AS {parts["score"]}, '
            f'{parts["maximum"]} WHERE {parts["score"]} = {parts["maximum"]} {parts["tail"]}')

def push_nonnegative_fill_filter(text, parameters):
    """Move a strict filter past a null-to-zero projection for its given bound."""
    import math

    ident = r'[A-Za-z_]\w*'
    pattern = (
        rf'^MATCH \((?P<node>{ident}):(?P<label>{ident})\) '
        rf'WHERE (?P<presence>\((?P=node)\.{ident} > 0\)) WITH (?P=node), '
        rf'CASE WHEN \((?P<value>(?P=node)\.{ident}) IS NOT NULL\) THEN (?P=value) '
        rf'ELSE toFloat\(0\) END AS (?P<alias>{ident}) '
        rf'WITH (?P=node), (?P=alias) WHERE \(*\s*(?P=alias) > toFloat\(\$(?P<bound>{ident})\)\)* '
        rf'(?P<tail>MATCH .+)$'
    )
    match = re.fullmatch(pattern, _compact_token_spacing(text))
    if match is None:
        return None
    p = match.groupdict()
    value = parameters.get(p['bound'])
    if type(value) not in (float, int):
        return None
    try:
        threshold = float(value)
    except OverflowError:
        return None
    if not math.isfinite(threshold) or threshold < 0:
        return None
    # Absent and NULL values cannot pass this strict comparison. Rows
    # surviving both predicates project the stored non-NULL value directly.
    return (f'MATCH ({p["node"]}:{p["label"]}) WHERE {p["value"]} > toFloat({threshold!r}) '
            f'AND {p["presence"]} WITH {p["node"]}, {p["value"]} AS {p["alias"]} {p["tail"]}',
            p['bound'])


def scan_derived_relationship(text, schema, dialect, indexes):
    """Scan a declared derived type without rechecking unused endpoint labels."""
    ident = r'[A-Za-z_]\w*'
    pattern = (rf'^MATCH \({ident}:(?P<src>{ident})\)-'
               rf'\[(?P<edge>{ident}):(?P<table>{ident})\]->\({ident}:(?P<dst>{ident})\) '
               rf'(?P<tail>RETURN sum\((?P=edge)\.{ident}\) AS (?:{ident}|`[^`]+`))$')
    match = re.fullmatch(pattern, _compact_token_spacing(text))
    if match is None:
        return None
    p = match.groupdict()
    if p['table'] + '()' not in indexes:
        return None
    kind, relation = schema.table(p['table'])
    if kind != 'REL' or relation is None:
        return None
    pairs = relation.get('vertex_type_pair_relations') or []
    if len(pairs) != 1 or p['table'].upper() in dialect.rel_names:
        return None
    pair = pairs[0]
    if (dialect.node_pattern('n', [pair['source_vertex']]) != 'n:' + p['src'] or
            dialect.node_pattern('n', [pair['destination_vertex']]) != 'n:' + p['dst']):
        return None
    return f'MATCH ()-[{p["edge"]}:{p["table"]}]->() {p["tail"]}'


def reuse_grouped_extreme_matches(text):
    """Carry matching rows into the second stage of a grouped arg-min/max."""
    from .syntax import closing

    ident = r'[A-Za-z_]\w*'
    first = (
        rf'MATCH \((?P<row>{ident}):(?P<row_label>{ident})\)-'
        rf'\[{ident}:(?P<key_edge>{ident})\]->\((?P<key>{ident}):{ident}\), '
        rf'\((?P=row)\)-\[{ident}:(?P<value_edge>{ident})\]->'
        rf'\((?P<value>{ident}):(?P<value_label>{ident})\) '
        rf'WHERE (?P<filter>.+) WITH (?P=key), '
        rf'(?P<extreme>min|max)\((?P=row)\.(?P<cost>{ident})\) AS (?P<alias>{ident})'
    )
    second = (
        rf'MATCH \((?P<row2>{ident}):(?P=row_label)\)-'
        rf'\[(?P<rel1>{ident}):(?P=key_edge)\]->\((?P=key)\), '
        rf'\((?P=row2)\)-\[(?P<rel2>{ident}):(?P=value_edge)\]->'
        rf'\((?P<value2>{ident}):(?P=value_label)\) WHERE (?P<filter2>.+?) (?P<tail>RETURN .+)$'
    )
    match = re.fullmatch(first + ' ' + second, _compact_token_spacing(text))
    if match is None:
        return None
    p = match.groupdict()
    if len({p[name] for name in ('row', 'row2', 'key', 'value', 'value2', 'alias')}) != 6:
        return None
    tokenize, render = _tok()
    aliases = {p['row2']: p['row'], p['value2']: p['value']}

    def conjuncts(tokens):
        if tokens and tokens[0].text == '(' and closing(tokens, 0) == len(tokens) - 1:
            return conjuncts(tokens[1:-1])
        depth = 0
        for i, token in enumerate(tokens):
            depth += token.text in '([{'
            depth -= token.text in ')]}'
            if depth == 0 and token.kind == 'ident' and token.upper == 'AND':
                return conjuncts(tokens[:i]) + conjuncts(tokens[i + 1:])
        return [tokens]

    def key(tokens, renames=None):
        return tuple((renames or {}).get(token.text, token.text)
                     if token.kind == 'ident' and i + 1 < len(tokens) and tokens[i + 1].text == '.'
                     else token.text for i, token in enumerate(tokens))

    def property_owners(tokens):
        return {token.text for token, next_token in zip(tokens, tokens[1:]) if next_token.text == '.'}

    first_terms = conjuncts(tokenize(p['filter']))
    scalar_operators = {('=',), ('<>',), ('>',), ('<',), ('>=',), ('<=',),
                        ('STARTS', 'WITH'), ('ENDS', 'WITH')}
    if any(len(term) < 5 or term[1].text != '.' or
           tuple(t.upper for t in term[3:-1]) not in scalar_operators or
           term[-1].kind not in ('param', 'number', 'string') for term in first_terms):
        return None
    first_keys = {key(term) for term in first_terms}
    second_keys = {key(term, aliases) for term in conjuncts(tokenize(p['filter2']))}
    equality = (p['row'], '.', p['cost'], '=', p['alias'])
    if equality not in second_keys:
        return None
    second_keys.remove(equality)
    if not second_keys <= first_keys or any(
            property_owners(term) != {p['key']} for term in first_terms if key(term) not in second_keys):
        return None

    names = {token.text.strip('`') for token in tokenize(text) if token.kind in ('ident', 'quoted')}
    tail = tokenize(p['tail'])
    projection = re.split(r' (?:ORDER BY|SKIP|LIMIT) ', p['tail'], maxsplit=1)[0]
    if not re.fullmatch(rf'RETURN {ident}\.{ident} AS {ident}(?:, {ident}\.{ident} AS {ident})*', projection):
        return None
    if {'cico_offers', 'cico_offer'} & names or any(
            token.text.strip('`') in (p['row2'], p['rel1'], p['rel2'])
            for token in tail if token.kind in ('ident', 'quoted')):
        return None
    fields = {}
    for i, token in enumerate(tail):
        if token.kind not in ('ident', 'quoted') or token.text.strip('`') != p['value2']:
            continue
        if i + 2 >= len(tail) or tail[i + 1].text != '.' or tail[i + 2].kind != 'ident':
            return None
        column = tail[i + 2].text
        token.text = 'cico_offer'
        tail[i + 2].text = fields.setdefault(column, f'v{len(fields)}')
    if not fields:
        return None

    values = ', '.join(f'{field}: {p["value"]}.{column}' for column, field in fields.items())
    prefix = _compact_token_spacing(text)[:match.end('alias')]
    return (f'{prefix}, collect({{cost: {p["row"]}.{p["cost"]}, {values}}}) AS cico_offers '
            f'UNWIND cico_offers AS cico_offer WITH {p["key"]}, {p["alias"]}, cico_offer '
            f'WHERE cico_offer.cost = {p["alias"]} {render(tail)}')


def project_group_constant_max(text):
    """Use DISTINCT when a MAX operand is constant on its projected node group."""
    ident = r'[A-Za-z_]\w*'
    aggregate = re.compile(
        rf'\bWITH (?P<keys>(?:{ident},\s*)+)max\('
        rf'(?P<value>CASE WHEN \((?P<owner>{ident})\.(?P<prop>{ident}) > 0\) '
        rf'THEN (?P=owner)\.(?P=prop) ELSE 0 END)\) AS (?P<name>{ident})$'
    )
    parts = split_parts(_compact_token_spacing(text))
    if not parts:
        return None
    changed = False
    for i, part in enumerate(parts):
        match = aggregate.search(part)
        if match is None:
            continue
        keys = {key.strip() for key in match['keys'].split(',') if key.strip()}
        if match['owner'] not in keys:
            continue
        parts[i] = (part[:match.start()] + f'WITH DISTINCT {match["keys"]}'
                    f'{match["value"]} AS {match["name"]}')
        changed = True
    return ' '.join(parts) if changed else None


def simplify_null_and_zero_cases(text):
    """Use one strict comparison when NULL and zero have the same fallback."""
    tokenize, render = _tok()
    property_ref = r'[A-Za-z_]\w*\.[A-Za-z_]\w*'
    pattern = re.compile(
        rf'CASE WHEN \((?P<value>{property_ref}) IS NULL\) THEN (?P<default>[0-9]+) '
        rf'WHEN \((?P=value) = 0\) THEN (?P=default) ELSE (?P=value) END'
    )
    chunks, tokens = [], []
    for token in tokenize(text):
        if token.kind == 'string':
            chunks.extend((pattern.sub(r'CASE WHEN (\g<value> <> 0) THEN \g<value> ELSE \g<default> END',
                                       render(tokens)), render([token])))
            tokens = []
        else:
            tokens.append(token)
    chunks.append(pattern.sub(r'CASE WHEN (\g<value> <> 0) THEN \g<value> ELSE \g<default> END',
                              render(tokens)))
    simplified = ''.join(chunks)
    return simplified if simplified != text else None


def project_unique_relationship_pair(text, constraints, subsets=None):
    """Remove aggregation over a single relationship for each endpoint pair.
    `subsets` maps an edge-subset table to the table it was proven a subset
    of (at most one subset edge per ordered pair, each over a base edge in
    the same direction): the subset keeps the base table's uniqueness."""
    ident = r'[A-Za-z_]\w*'
    pattern = (
        rf'(?P<match>MATCH \((?P<src>{ident}):{ident}\)-'
        rf'\[(?P<edge>{ident}):(?P<type>{ident})\]-\((?P<dst>{ident}):{ident}\)(?: WHERE .+?)?) '
        rf'(?P<projection>WITH|RETURN) id\((?P=src)\) AS (?P<src_alias>{ident}), '
        rf'id\((?P=dst)\) AS (?P<dst_alias>{ident}), (?P<tail>.+)'
    )
    match = re.fullmatch(pattern, _compact_token_spacing(text))
    if match is None:
        return None
    p = match.groupdict()
    tokenize, _ = _tok()
    if _top_level(tokenize(p['match'])) != [(0, 'MATCH')]:
        return None
    base = (subsets or {}).get(p['type'].upper(), p['type'])
    premise = next((c for c in constraints.items if c.kind == 'unique_undirected_edge'
                    and c.rel.upper() == base.upper()), None)
    if premise is None:
        return None
    # The premise to check on the data is the base table's own constraint.
    described = premise.describe()
    prop = rf'{p["edge"]}\.{ident}'
    aggregate = re.compile(rf'\b(?:sum\((?P<sum>\({prop} \+ {prop}\))\)|min\((?P<min>{prop})\))')
    value = aggregate.search(p['tail'])
    if value is None:
        return None
    tail = p['tail']
    replacement = f'coalesce({value["sum"]}, 0)' if value['sum'] else value['min']
    return (f'{p["match"]} {p["projection"]} id({p["src"]}) AS {p["src_alias"]}, '
            f'id({p["dst"]}) AS {p["dst_alias"]}, {tail[:value.start()]}{replacement}{tail[value.end():]}',
            described)


def split_scalar_label_union(text, schema):
    """Distribute a global SUM over two schema-disjoint label branches."""
    ident = r'[A-Za-z_]\w*'
    pattern = (
        rf'MATCH \((?P<node>{ident}):(?P<left>{ident}):(?P<right>{ident})\)-'
        rf'\[{ident}:(?P<one>{ident}\|{ident})\]->\({ident}:(?P<label1>{ident})\), '
        rf'\((?P=node)\)-\[{ident}:(?P<two>{ident}\|{ident})\]->\({ident}:(?P<label2>{ident})\) '
        rf'WITH CASE WHEN \(sum\((?P<value>.+)\) IS NULL\) THEN 0 ELSE sum\((?P=value)\) END AS (?P<total>{ident}) '
        rf'MATCH \((?P<anchor>{ident}):(?P<anchor_label>{ident})\) WITH (?P=total), (?P=anchor) LIMIT 1 '
        rf'RETURN (?P=total) AS (?P<alias>{ident}|`[^`]+`)'
    )
    match = re.fullmatch(pattern, _compact_token_spacing(text))
    if match is None:
        return None
    p = match.groupdict()
    branches = {p['left']: [], p['right']: []}
    for name, dest in (('one', 'label1'), ('two', 'label2')):
        for rel in p[name].split('|'):
            kind, edge = schema.table(rel)
            if kind != 'REL' or len(edge.get('vertex_type_pair_relations') or []) != 1:
                return None
            pair = edge['vertex_type_pair_relations'][0]
            if pair['source_vertex'] not in branches or pair['destination_vertex'] != p[dest]:
                return None
            branches[pair['source_vertex']].append((rel, p[dest]))
        if len({len(edges) for edges in branches.values()}) != 1:
            return None
    tokenize, _ = _tok()
    value_tokens = tokenize(p['value'])
    scalar_words = {'CASE', 'WHEN', 'THEN', 'ELSE', 'END', 'IS', 'NOT', 'NULL', 'AND', 'OR'}
    for i, token in enumerate(value_tokens):
        if token.text == '.' and (i == 0 or value_tokens[i - 1].text != p['node']):
            return None
        if (token.kind == 'ident' and token.text != p['node'] and token.upper not in scalar_words
                and (i == 0 or value_tokens[i - 1].text != '.')):
            return None
    names = {t.text.strip('`') for t in tokenize(text) if t.kind in ('ident', 'quoted')}
    if names & {'cico_arm1', 'cico_arm2'}:
        return None
    first, second = (', '.join(f'({p["node"]}:{label})-[:{rel}]->(:{dest})' if j == 0
                               else f'({p["node"]})-[:{rel}]->(:{dest})'
                               for j, (rel, dest) in enumerate(edges))
                     for label, edges in reversed(list(branches.items())))
    return (f'MATCH {first} WITH coalesce(sum({p["value"]}), 0) AS cico_arm1 '
            f'OPTIONAL MATCH {second} WITH cico_arm1, '
            f'coalesce(sum(CASE WHEN {p["node"]} IS NULL THEN 0 ELSE {p["value"]} END), 0) AS cico_arm2 '
            f'MATCH ({p["anchor"]}:{p["anchor_label"]}) WITH cico_arm1, cico_arm2, {p["anchor"]} LIMIT 1 '
            f'RETURN cico_arm1 + cico_arm2 AS {p["alias"]}')


# ---------------------------------------------------------------- state guards
STATE_ROW_COUNT_PREFIX = '__neug_fill_state_n_rows_'


class _Unparsed(Exception):
    pass


_ANY = object()             # an unknown scalar
_BOOL_ANY = frozenset((True, False, None))


class _AbstractExpression:
    """Three-valued abstract evaluation of one WHERE conjunct.

    Every result is the set of values the expression can take. Properties
    `var.column` of the given columns take the scenario value; every other
    variable, property, function or construct that is not modelled takes
    any value (_ANY / _BOOL_ANY), so the result over-approximates."""

    COMPARISONS = {'=': lambda a, b: a == b, '<>': lambda a, b: a != b, '<': lambda a, b: a < b,
                   '>': lambda a, b: a > b, '<=': lambda a, b: a <= b, '>=': lambda a, b: a >= b}
    ARITHMETIC = {'+': lambda a, b: a + b, '-': lambda a, b: a - b, '*': lambda a, b: a * b}
    CASTS = {'TOFLOAT': float, 'TOINTEGER': int}

    def __init__(self, tokens, var, values, parameters):
        self.tokens, self.i = tokens, 0
        self.var, self.values, self.parameters = var, values, parameters or {}
        self.used_parameters = set()

    # -- token helpers
    def peek(self, offset=0):
        j = self.i + offset
        return self.tokens[j] if j < len(self.tokens) else None

    def word(self, offset=0):
        t = self.peek(offset)
        return t.upper if t is not None and t.kind == 'ident' else None

    def take(self, text=None):
        t = self.peek()
        if t is None or (text is not None and t.upper != text.upper()):
            raise _Unparsed(text)
        self.i += 1
        return t

    def skip_balanced(self):
        """Skip one bracketed group starting at the current token."""
        pairs = {'(': ')', '[': ']', '{': '}'}
        depth = 0
        while True:
            t = self.take()
            if t.text in pairs:
                depth += 1
            elif t.text in pairs.values():
                depth -= 1
                if depth == 0:
                    return

    # -- grammar
    def evaluate(self):
        value = self.disjunction()
        if self.peek() is not None:
            raise _Unparsed('trailing tokens')
        return value

    def disjunction(self):
        value = self.exclusive()
        while self.word() == 'OR':
            self.take()
            right = self.exclusive()
            value = self.lift(value, right, self._or)
        return value

    def exclusive(self):
        value = self.conjunction()
        while self.word() == 'XOR':
            self.take()
            self.conjunction()
            value = _BOOL_ANY
        return value

    def conjunction(self):
        value = self.negation()
        while self.word() == 'AND':
            self.take()
            right = self.negation()
            value = self.lift(value, right, self._and)
        return value

    def negation(self):
        if self.word() == 'NOT':
            self.take()
            return frozenset(None if v is None else (not v) if isinstance(v, bool) else v
                             for v in self.bools(self.negation()))
        return self.comparison()

    def comparison(self):
        value = self.additive()
        while True:
            t = self.peek()
            if t is not None and t.kind == 'punct' and t.text in self.COMPARISONS:
                self.take()
                right = self.additive()
                value = self.lift(value, right, self._compare(self.COMPARISONS[t.text]))
            elif self.word() == 'IS':
                self.take()
                negated = self.word() == 'NOT'
                if negated:
                    self.take()
                self.take('NULL')
                value = frozenset((v is None) != negated if v is not _ANY else b
                                  for v in value for b in ((True, False) if v is _ANY else (None,)))
            elif self.word() in ('IN', 'CONTAINS', 'STARTS', 'ENDS') or (t is not None and t.text == '=~'):
                if self.word() in ('STARTS', 'ENDS'):
                    self.take()
                    self.take('WITH')
                else:
                    self.take()
                self.additive()
                value = _BOOL_ANY
            else:
                return value

    def additive(self):
        value = self.multiplicative()
        while self.peek() is not None and self.peek().text in ('+', '-'):
            op = self.take().text
            value = self.lift(value, self.multiplicative(), self._arith(self.ARITHMETIC[op]))
        return value

    def multiplicative(self):
        value = self.unary()
        while self.peek() is not None and self.peek().text in ('*', '/', '%', '^'):
            op = self.take().text
            right = self.unary()
            value = self.lift(value, right, self._arith(self.ARITHMETIC[op])) if op == '*' else \
                frozenset(None if None in (a, b) else _ANY for a in value for b in right)
        return value

    def unary(self):
        if self.peek() is not None and self.peek().text in ('-', '+'):
            sign = self.take().text
            value = self.unary()
            return frozenset(v if v is None or v is _ANY or sign == '+' else
                             (-v if isinstance(v, (int, float)) and not isinstance(v, bool) else _ANY)
                             for v in value)
        return self.postfix(self.primary())

    def postfix(self, value):
        while self.peek() is not None and self.peek().text in ('.', '['):
            if self.peek().text == '.':
                self.take()
                self.take()
            else:
                self.skip_balanced()
            value = frozenset((_ANY,))
        return value

    def primary(self):
        t = self.peek()
        if t is None:
            raise _Unparsed('end')
        if t.text == '(':
            self.take()
            value = self.disjunction()
            self.take(')')
            return value
        if t.text in ('[', '{'):
            self.skip_balanced()
            return frozenset((_ANY,))
        if t.kind == 'number':
            self.take()
            return frozenset((float(t.text) if any(c in t.text for c in '.eE') else int(t.text),))
        if t.kind == 'string':
            from .neo4j import _unquote
            self.take()
            return frozenset((_unquote(t.text) if t.text[0] == "'" else t.text[1:-1],))
        if t.kind == 'param':
            self.take()
            name = t.text[1:]
            if name in self.parameters and type(self.parameters[name]) in (int, float, str, bool):
                self.used_parameters.add(name)
                return frozenset((self.parameters[name],))
            return frozenset((_ANY,))
        if t.kind in ('ident', 'quoted'):
            from .neo4j import _ident
            word = self.word()
            if word in ('TRUE', 'FALSE'):
                self.take()
                return frozenset((word == 'TRUE',))
            if word == 'NULL':
                self.take()
                return frozenset((None,))
            if word == 'CASE':
                depth = 0
                while True:
                    w = self.word()
                    self.take()
                    if w == 'CASE':
                        depth += 1
                    elif w == 'END':
                        depth -= 1
                        if depth == 0:
                            return frozenset((_ANY,))
            nxt = self.peek(1)
            if nxt is not None and nxt.text == '{':          # EXISTS { }, COUNT { }
                self.take()
                self.skip_balanced()
                return frozenset((_ANY,))
            if nxt is not None and nxt.text == '(':          # function call
                self.take()
                self.take('(')
                if word == 'CAST':
                    self.disjunction()
                    self.take('AS')
                    while self.peek() is not None and self.peek().text != ')':
                        self.take()
                    self.take(')')
                    return frozenset((_ANY,))
                args = []
                if self.peek() is not None and self.peek().text != ')':
                    if self.word() == 'DISTINCT':
                        self.take()
                    args.append(self.disjunction())
                    while self.peek() is not None and self.peek().text == ',':
                        self.take()
                        args.append(self.disjunction())
                self.take(')')
                cast = self.CASTS.get(word)
                if cast is not None and len(args) == 1:
                    return frozenset(v if v is None or v is _ANY else self._cast(cast, v) for v in args[0])
                return frozenset((_ANY,))
            self.take()
            if nxt is not None and nxt.text == '.' and _ident(t) == self.var:
                self.take('.')
                prop = self.take()
                if prop.kind not in ('ident', 'quoted'):
                    raise _Unparsed('property')
                name = _ident(prop)
                if name in self.values:
                    return frozenset((self.values[name],))
                return frozenset((_ANY,))
            return frozenset((_ANY,))
        raise _Unparsed(t.text)

    # -- value lattice
    @staticmethod
    def _cast(cast, value):
        try:
            return cast(value) if not isinstance(value, bool) else _ANY
        except (TypeError, ValueError, OverflowError):
            return _ANY

    @staticmethod
    def bools(values):
        out = set()
        for v in values:
            out.update(_BOOL_ANY if v is _ANY or not (v is None or isinstance(v, bool)) else (v,))
        return frozenset(out)

    def lift(self, left, right, op):
        out = set()
        for a in left:
            for b in right:
                out.update(op(a, b))
        return frozenset(out)

    def _and(self, a, b):
        out = set()
        for x in self.bools((a,)):
            for y in self.bools((b,)):
                out.add(False if False in (x, y) else None if None in (x, y) else True)
        return out

    def _or(self, a, b):
        out = set()
        for x in self.bools((a,)):
            for y in self.bools((b,)):
                out.add(True if True in (x, y) else None if None in (x, y) else False)
        return out

    @staticmethod
    def _compare(fn):
        def op(a, b):
            if a is None or b is None:      # any comparison with NULL is NULL
                return (None,)
            if a is _ANY or b is _ANY:
                return _BOOL_ANY
            numeric = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool)
            if numeric(a) != numeric(b) or isinstance(a, bool) != isinstance(b, bool):
                # Cypher: equality of different types is false; ordering is NULL.
                return ((a == b) if fn in (_AbstractExpression.COMPARISONS['='],) else
                        (a != b) if fn is _AbstractExpression.COMPARISONS['<>'] else None,)
            try:
                return (bool(fn(a, b)),)
            except TypeError:
                return _BOOL_ANY
        return op

    @staticmethod
    def _arith(fn):
        def op(a, b):
            if a is None or b is None:
                return (None,)
            if a is _ANY or b is _ANY:
                return (_ANY,)
            try:
                return (fn(a, b),)
            except TypeError:
                return (_ANY,)
        return op


def _where_ranges(tokens):
    """[(start, end)] token ranges of WHERE expressions, at any nesting depth."""
    from .neo4j import CLAUSE_END
    ranges = []
    for i, t in enumerate(tokens):
        if t.kind != 'ident' or t.upper != 'WHERE' or (i and tokens[i - 1].text == '.'):
            continue
        depth, j = 0, i + 1
        while j < len(tokens):
            u = tokens[j]
            if u.text in ('(', '[', '{'):
                depth += 1
            elif u.text in (')', ']', '}'):
                depth -= 1
                if depth < 0:
                    break
            elif (depth == 0 and u.kind == 'ident' and u.upper in CLAUSE_END and
                  not (u.upper == 'WITH' and tokens[j - 1].kind == 'ident'
                       and tokens[j - 1].upper in ('STARTS', 'ENDS'))):
                break
            j += 1
        ranges.append((i + 1, j))
    return ranges


def _wrapped(tokens):
    """True when the whole token list is one parenthesized group."""
    if len(tokens) < 2 or tokens[0].text != '(' or tokens[-1].text != ')':
        return False
    depth = 0
    for k, t in enumerate(tokens):
        depth += t.text in ('(', '[', '{')
        depth -= t.text in (')', ']', '}')
        if depth == 0 and k != len(tokens) - 1:
            return False
    return True


def _conjuncts(tokens):
    """Top-level AND operands of a boolean expression (flattened)."""
    while _wrapped(tokens):
        tokens = tokens[1:-1]
    depth, cuts = 0, []
    for k, t in enumerate(tokens):
        if t.text in ('(', '[', '{'):
            depth += 1
        elif t.text in (')', ']', '}'):
            depth -= 1
        elif depth == 0 and t.kind == 'ident' and t.upper in ('OR', 'XOR'):
            return [tokens]
        elif depth == 0 and t.kind == 'ident' and t.upper in ('AND', 'CASE', 'END'):
            if t.upper == 'AND':
                cuts.append(k)
    # AND inside a CASE expression at depth 0 is not a conjunction operator.
    if any(t.kind == 'ident' and t.upper == 'CASE' for t in tokens):
        return [tokens]
    if not cuts:
        return [tokens]
    parts, start = [], 0
    for k in cuts + [len(tokens)]:
        parts.append(tokens[start:k])
        start = k + 1
    if any(not part for part in parts):
        return [tokens]
    return [c for part in parts for c in _conjuncts(part)]


def _state_guard(tokens):
    """(variable, state column) of `v.__neug_fill_state_n_rows_* > 0`, else None."""
    from .neo4j import _ident
    while _wrapped(tokens):
        tokens = tokens[1:-1]
    if (len(tokens) == 5 and tokens[1].text == '.' and tokens[3].text == '>' and tokens[4].text == '0'
            and tokens[0].kind in ('ident', 'quoted') and tokens[2].kind in ('ident', 'quoted')
            and _ident(tokens[2]).startswith(STATE_ROW_COUNT_PREFIX)):
        return _ident(tokens[0]), _ident(tokens[2])
    return None


def _never_true(conjunct, var, scenarios, parameters):
    """True (and the parameters consulted) when the conjunct is not TRUE in
    any scenario assignment of var's FILL columns; else (False, set()).
    Parameter values are consulted only when the proof needs them."""
    if parameters:
        proved, _ = _never_true(conjunct, var, scenarios, None)
        if proved:
            return True, set()
    used = set()
    for values in scenarios:
        evaluator = _AbstractExpression(conjunct, var, values, parameters)
        try:
            result = evaluator.bools(evaluator.evaluate())
        except (_Unparsed, IndexError, AttributeError):
            return False, set()
        if True in result:
            return False, set()
        used |= evaluator.used_parameters
    return True, used


def drop_implied_state_guards(text, state_columns, parameters=None):
    """Drop FILL group-presence guards implied by another conjunct.

    `v.<state> > 0` (the FILL group's source row count) is TRUE exactly for
    the nodes/relationships holding a group of that FILL. A node outside
    every group keeps each FILL column at its declared DEFAULT, or NULL
    without one (materialize.py resets them before the build). When another
    conjunct of the same WHERE reads v's columns of the same FILL and is not
    TRUE for those absent values, that conjunct is FALSE/NULL wherever the guard
    is FALSE, so the WHERE keeps exactly the same rows without the guard.
    Identical conjuncts are kept once. Returns (text, consulted parameter
    names) or None when nothing changes.

    state_columns: {state column: {FILL column: default value or None}}."""
    tokenize, render = _tok()
    from .neo4j import Tok
    tokens = tokenize(text)
    changed, used = False, set()
    for start, end in reversed(_where_ranges(tokens)):
        conjuncts = _conjuncts(tokens[start:end])
        if len(conjuncts) < 2:
            continue
        keep, seen = [], set()
        for k, conjunct in enumerate(conjuncts):
            key = ' '.join(t.text for t in conjunct)
            if key in seen:
                changed = True
                continue
            guard = _state_guard(conjunct)
            if guard is not None and guard[1] in state_columns:
                var, state = guard
                columns = state_columns[state]
                # The build resets every column to its DEFAULT (NULL without one).
                scenarios = [dict.fromkeys(columns, None)]
                if any(d is not None for d in columns.values()):
                    scenarios.append(dict(columns))
                others = [c for j, c in enumerate(conjuncts) if j != k and _state_guard(c) is None]
                implied = False
                for other in others:
                    ok, consulted = _never_true(other, var, scenarios, parameters)
                    if ok:
                        implied, used = True, used | consulted
                        break
                if implied:
                    changed = True
                    continue
            seen.add(key)
            keep.append(conjunct)
        if len(keep) == len(conjuncts):
            continue
        expression = ' AND '.join(render(c) if _wrapped(c) else '(' + render(c) + ')' for c in keep)
        tokens[start:end] = [Tok('raw', expression, ' ')]
    if not changed:
        return None
    return render(tokens), sorted(used)



def _items(tokens):
    """Top-level comma-separated items of a projection list (token lists)."""
    out, depth, start = [], 0, 0
    for k, t in enumerate(tokens):
        if t.text in ("(", "[", "{"):
            depth += 1
        elif t.text in (")", "]", "}"):
            depth -= 1
        elif t.text == "," and depth == 0:
            out.append(tokens[start:k])
            start = k + 1
    out.append(tokens[start:])
    return out


def _clauses(part):
    tokenize, _ = _tok()
    tokens = tokenize(part)
    starts = _top_level(tokens)
    bounds = [i for i, _ in starts] + [len(tokens)]
    return [(w, tokens[bounds[n]:bounds[n + 1]]) for n, (_, w) in enumerate(starts)]


def factor_inequality_join(text):
    """Neo4j: a global sum over a join of two expansions of one node that
    differ only by `a <> b`, as a per-node list (the manual LSQB Q5 shape).

        MATCH (m:L)-[r:T1]->(a:A), (m)-[x:T2]->(b:B) WHERE a <> b [AND w]
        RETURN sum(E) AS c                       (or count(*))
    ->
        MATCH (m:L) USING SCAN m:L WHERE EXISTS { (m)-[:T2]->() }
        WITH m, [(m)-[r:T1]->(a:A) | a] AS l WHERE size(l) > 0
        MATCH (m)-[x:T2]->(b:B) [WHERE w]
        RETURN sum(E * size([a IN l WHERE a <> b])) AS c

    T1 <> T2, so Neo4j's relationship uniqueness never relates r and x; r
    and a occur only in `a <> b` (E and w never read them). The rows of the
    join for one (m, x, b) are the (r, a) of m with a <> b, one per
    relationship, which the pattern comprehension also lists one per
    relationship: their number is size([...]) and every row has the same E.
    Hence sum(E) = sum over (m, x, b) of E * size(...): a NULL E is ignored
    on both sides, and a (m, x, b) without such an (r, a) contributes
    E * 0 = 0, which the caller allows only for an INT64 sum (no NaN). Rows
    of an m without x, or with an empty list, contribute nothing, so the
    EXISTS and size(l) > 0 filters and the label scan hint keep the sum; an
    empty input sums to 0 on both sides. Returns (text, list side) or None."""
    from .neo4j import _ident
    tokenize, render = _tok()
    parts = split_parts(text)
    if not parts or len(parts) != 1:
        return None
    clauses = _clauses(parts[0])
    if [w for w, _ in clauses] != ['MATCH', 'RETURN']:
        return None
    match = clauses[0][1][1:]
    where = next((k for k, t in enumerate(match) if t.kind == 'ident' and t.upper == 'WHERE'), None)
    if where is None:
        return None
    pattern = _compact_token_spacing(render(match[:where]))
    v = r'[A-Za-z_]\w*'
    hop = (rf'\((?P<m{{i}}>{v})(?::(?P<ml{{i}}>{v}))?\)(?P<d{{i}}><-|-)\[(?P<r{{i}}>{v}):(?P<t{{i}}>{v})\]'
           rf'(?P<e{{i}}>->|-)\((?P<n{{i}}>{v})(?::(?P<nl{{i}}>{v}))?\)')
    m = re.fullmatch(hop.format(i=1) + ', ' + hop.format(i=2), pattern)
    if m is None or m['m1'] != m['m2'] or m['ml1'] and m['ml2'] and m['ml1'] != m['ml2']:
        return None
    for i in (1, 2):
        if (m[f'd{i}'], m[f'e{i}']) not in (('-', '->'), ('<-', '-')):
            return None
    if m['t1'] == m['t2'] or len({m['m1'], m['r1'], m['n1'], m['r2'], m['n2']}) != 5:
        return None
    node, label = m['m1'], m['ml1'] or m['ml2']
    ret = clauses[1][1][1:]
    if ret and ret[0].kind == 'ident' and ret[0].upper == 'DISTINCT':
        return None
    item = _compact_token_spacing(render(ret))
    agg = re.fullmatch(rf'(?:(?P<sum>sum)\((?P<arg>.+)\)|count\(\*\)) AS (?P<alias>{v}|`[^`]+`)', item, re.I)
    if agg is None or agg['arg'] is not None and not _wrapped(tokenize('(' + agg['arg'] + ')')):
        return None

    def names(tokens):
        return {_ident(t) for k, t in enumerate(tokens) if t.kind in ('ident', 'quoted')
                and not (k and tokens[k - 1].text == '.')
                and not (k + 1 < len(tokens) and tokens[k + 1].text in ('(', '{'))}

    arg_names = names(tokenize(agg['arg'])) if agg['arg'] else set()
    for listed, driven in ((1, 2), (2, 1)):
        r, a, b = m[f'r{listed}'], m[f'n{listed}'], m[f'n{driven}']
        if {r, a} & arg_names:
            continue
        rest, found = [], False
        for conjunct in _conjuncts(match[where + 1:]):
            compact = _compact_token_spacing(render(conjunct))
            while compact.startswith('(') and compact.endswith(')') and _wrapped(tokenize(compact)):
                compact = compact[1:-1]
            if not found and compact in (f'{a} <> {b}', f'{b} <> {a}'):
                found = True
                continue
            if {r, a} & names(conjunct):
                break
            rest.append(render(conjunct).strip())
        else:
            if not found:
                continue
            hop_text = lambda i, head: (f"{head}{m[f'd{i}']}[{m[f'r{i}']}:{m[f't{i}']}]{m[f'e{i}']}"  # noqa: E731
                                        f"({m[f'n{i}']}{':' + m[f'nl{i}'] if m[f'nl{i}'] else ''})")
            filt = (' WHERE ' + ' AND '.join(rest)) if rest else ''
            drive = 'MATCH ' + hop_text(driven, f'({node})') + filt
            weight = f'size([{a} IN cico_l WHERE {a} <> {b}])'
            value = f'({agg["arg"]}) * {weight}' if agg['arg'] else weight
            head = f'MATCH ({node}:{label}) USING SCAN {node}:{label}' if label else f'MATCH ({node})'
            # The guard only needs to be implied by the driven MATCH: a bare
            # relationship of the driven type is a degree lookup.
            guard = f"({node}){m[f'd{driven}']}[:{m[f't{driven}']}]{m[f'e{driven}']}()"
            out = (f'{head} WHERE EXISTS {{ {guard} }} '
                   f'WITH {node}, [{hop_text(listed, f"({node})")} | {a}] AS cico_l WHERE size(cico_l) > 0 '
                   f'{drive} RETURN sum({value}) AS {agg["alias"]}')
            return out, listed
    return None


def drop_dead_projections(text):
    """Remove WITH items that no later clause reads.

    Only a WITH without DISTINCT and without an aggregate is changed: its
    row count does not depend on its items, so an item whose alias is never
    read afterwards (and is not the only item) can go. A leading QueryPart
    that is just `WITH <items>` with every item dead is a single row that
    the next clause consumes as its input row; it is removed when the next
    QueryPart starts with MATCH (the MATCH then starts from the implicit
    single row, the same input). Repeated to a fixpoint, right to left."""
    from .neo4j import _ident
    tokenize, render = _tok()
    parts = split_parts(text)
    if not parts or len(parts) < 2:
        return None
    aggregates = {'COUNT', 'SUM', 'MIN', 'MAX', 'AVG', 'COLLECT', 'STDEV', 'STDEVP',
                  'PERCENTILECONT', 'PERCENTILEDISC'}

    def reads(tokens):
        return {_ident(t) for k, t in enumerate(tokens) if t.kind in ('ident', 'quoted')
                and not (k and tokens[k - 1].text == '.')
                and not (k + 1 < len(tokens) and tokens[k + 1].text == '(')}

    parts = list(parts)
    changed = False
    for i in range(len(parts) - 2, -1, -1):
        tokens = tokenize(parts[i])
        clauses = _top_level(tokens)
        if not clauses or clauses[-1][1] != 'WITH':
            continue
        start = clauses[-1][0]
        body = tokens[start + 1:]
        if not body or body[0].kind == 'ident' and body[0].upper == 'DISTINCT' or body[0].text == '*':
            continue
        depth, stop = 0, len(body)
        for k, t in enumerate(body):
            if t.text in ('(', '[', '{'):
                depth += 1
            elif t.text in (')', ']', '}'):
                depth -= 1
            elif depth == 0 and t.kind == 'ident' and t.upper in ('WHERE', 'ORDER', 'SKIP', 'LIMIT'):
                stop = k
                break
        items = _items(body[:stop])
        if any(t.kind == 'ident' and t.upper in aggregates and k + 1 < len(item) and item[k + 1].text == '('
               for item in items for k, t in enumerate(item)):
            continue
        rest_tokens = tokenize(' '.join(parts[i + 1:]))
        if any(t.text == '*' and k and rest_tokens[k - 1].kind == 'ident' and rest_tokens[k - 1].upper in
               ('WITH', 'RETURN', 'DISTINCT') for k, t in enumerate(rest_tokens)):
            return None                                    # WITH * / RETURN * read everything
        later = reads(body[stop:]) | reads(rest_tokens)
        keep = []
        for item in items:
            if len(item) >= 3 and item[-2].kind == 'ident' and item[-2].upper == 'AS':
                alias = _ident(item[-1])
            elif len(item) == 1 and item[0].kind in ('ident', 'quoted'):
                alias = _ident(item[0])
            else:
                keep = None
                break
            if alias in later:
                keep.append(item)
        if keep is None or len(keep) == len(items):
            continue
        if not keep:
            following = _top_level(tokenize(parts[i + 1]))
            if i == 0 and len(clauses) == 1 and stop == len(body) and following and following[0][1] == 'MATCH':
                parts.pop(0)
                changed = True
            continue
        parts[i] = render(tokens[:start + 1]) + ' ' + ', '.join(render(item).strip() for item in keep) + \
            (' ' + render(body[stop:]) if stop < len(body) else '')
        changed = True
    return ' '.join(parts) if changed else None


def fold_matched_edge_lookups(text, unique_undirected):
    """Kuzu: read relationship carriers from an R edge the query already matched.

    edge_carriers.py prints, per existence test between bound nodes x, y,
        OPTIONAL MATCH (x)-[k1:R]->(y) OPTIONAL MATCH (y)-[k2:R]->(x)
        WITH cols, CASE WHEN k1 IS NOT NULL THEN coalesce(k1.C1, 0) > 0
                        WHEN k2 IS NOT NULL THEN coalesce(k2.C2, 0) > 0
                        ELSE <fallback> END AS f ...
    When the first QueryPart is `MATCH ... (x)-[e:R]-(y) ... WITH ...` (one R
    relationship, between the same two nodes, carried with x and y) and R
    has at most one relationship per unordered node pair (declared
    unique_undirected_edge), every row has exactly one R relationship
    between x and y, namely e: k1 = e when e is stored x -> y, otherwise
    k2 = e, and the fallback is unreachable.  So the CASE equals
        CASE WHEN fwd THEN coalesce(e.C1, 0) > 0 ELSE coalesce(e.C2, 0) > 0 END
    with fwd = (an x -> y R relationship exists), found once by
    `OPTIONAL MATCH (x)-[d:R]->(y)` (at most one row each, so one row per
    input row, as for the two lookups it replaces).  e and fwd are carried
    through the projections in between; adding them to a DISTINCT keeps its
    groups (both are functions of x and y, which it keeps).  Kuzu's
    start_node() follows the traversal on an undirected match, hence the
    directed lookup.  unique_undirected(R) -> premise text or None.
    Returns (text, premise) or None."""
    from .neo4j import _ident
    tokenize, render = _tok()
    parts = split_parts(text)
    if not parts or len(parts) < 3:
        return None
    v = r'[A-Za-z_]\w*'
    lookup = re.compile(
        rf'OPTIONAL MATCH \((?P<x>{v})\)-\[(?P<k1>{v}):(?P<r>{v})\]->\((?P<y>{v})\) '
        rf'OPTIONAL MATCH \((?P=y)\)-\[(?P<k2>{v}):(?P=r)\]->\((?P=x)\) '
        rf'WITH (?P<cols>.+?), CASE WHEN (?P=k1) IS NOT NULL THEN coalesce\((?P=k1)\.(?P<c1>{v}), 0\) > 0 '
        rf'WHEN (?P=k2) IS NOT NULL THEN coalesce\((?P=k2)\.(?P<c2>{v}), 0\) > 0 '
        rf'ELSE EXISTS \{{[^{{}}]*\}} END AS (?P<flag>{v})(?P<rest>(?: .*)?)', re.S)
    compact = [_compact_token_spacing(render(tokenize(p))) for p in parts]
    found = {i: lookup.fullmatch(c) for i, c in enumerate(compact)}
    found = {i: m for i, m in found.items() if m}
    if not found or 0 in found:
        return None
    rel = {m['r'] for m in found.values()}
    first, last = min(found), max(found)
    if len(rel) != 1:
        return None
    rel = rel.pop()
    premise = unique_undirected(rel)
    if premise is None:
        return None
    x, y = found[first]['x'], found[first]['y']
    if any({m['x'], m['y']} != {x, y} for m in found.values()):
        return None
    # The first QueryPart matches the edge.
    clauses = _clauses(parts[0])
    if [w for w, _ in clauses] != ['MATCH', 'WITH']:
        return None
    match_text = render(clauses[0][1])
    edge = re.compile(rf'\((?P<a>{v})(?::{v})?\)(?P<l><-|-)\[(?P<e>{v})?:{re.escape(rel)}\](?P<rr>->|-)\((?P<b>{v})(?::{v})?\)')
    hits = list(edge.finditer(match_text))
    if len(hits) != 1 or len(re.findall(rf':{re.escape(rel)}\b', match_text)) != 1 or \
            {hits[0]['a'], hits[0]['b']} != {x, y} or '*' in match_text[hits[0].start():hits[0].end()]:
        return None
    taken = {_ident(t) for t in tokenize(text) if t.kind in ('ident', 'quoted')}
    fresh = lambda base: next(n for n in [base] + [f'{base}{k}' for k in range(1, 99)] if n not in taken)  # noqa: E731
    e = hits[0]['e'] or fresh('cico_e')
    d, fwd = fresh('cico_d'), fresh('cico_fwd')
    h = hits[0]
    match_text = (match_text[:h.start()] + f"({h['a']}){h['l']}[{e}:{rel}]{h['rr']}({h['b']})" +
                  match_text[h.end():]) if not h['e'] else match_text

    def projection(part_tokens, extra):
        """Insert `extra` items into the last WITH of a part; None if it does
        not carry x and y bare or aggregates."""
        clauses_ = _top_level(part_tokens)
        start = clauses_[-1][0]
        if clauses_[-1][1] != 'WITH':
            return None
        body = part_tokens[start + 1:]
        lead = body[:1] if body and body[0].kind == 'ident' and body[0].upper == 'DISTINCT' else []
        body = body[len(lead):]
        depth, stop = 0, len(body)
        for k, t in enumerate(body):
            if t.text in ('(', '[', '{'):
                depth += 1
            elif t.text in (')', ']', '}'):
                depth -= 1
            elif depth == 0 and t.kind == 'ident' and t.upper in ('WHERE', 'ORDER', 'SKIP', 'LIMIT'):
                stop = k
                break
        items = [_compact_token_spacing(render(it)) for it in _items(body[:stop])]
        if x not in items or y not in items or any(re.search(r'\b(?:count|sum|min|max|avg|collect)\s*\(', it, re.I)
                                                  for it in items):
            return None
        new = items + [it for it in extra if it not in items]
        return (render(part_tokens[:start + 1]) + (' DISTINCT' if lead else '') + ' ' + ', '.join(new) +
                (' ' + render(body[stop:]) if stop < len(body) else ''))

    out = []
    head = projection(tokenize(match_text + ' ' + render(clauses[1][1])), [e])
    if head is None:
        return None
    out.append(head)
    for i in range(1, len(parts)):
        if i > last:
            out.append(parts[i])
            continue
        m = found.get(i)
        if m is None:
            words = [w for _, w in _top_level(tokenize(parts[i]))]
            if words != ['WITH']:
                return None
            text_i = projection(tokenize(parts[i]), [e] + ([fwd] if i > first else []))
            if text_i is None:
                return None
            out.append(text_i)
            continue
        cols = [_compact_token_spacing(render(it)) for it in _items(tokenize(m['cols']))]
        if x not in cols or y not in cols or e in cols or d in cols:
            return None
        same = (m['x'], m['y']) == (x, y)
        if i == first:
            test = f'{d} IS NOT NULL'
            lead = f"OPTIONAL MATCH ({x})-[{d}:{rel}]->({y}) WITH {', '.join(cols)}, {e}, {d} IS NOT NULL AS {fwd}"
        else:
            test = fwd if same else f'NOT {fwd}'
            lead = f"WITH {', '.join(cols)}, {e}, {fwd}"
        out.append(f"{lead}, CASE WHEN {test} THEN coalesce({e}.{m['c1']}, 0) > 0 "
                   f"ELSE coalesce({e}.{m['c2']}, 0) > 0 END AS {m['flag']}{m['rest']}")
    return ' '.join(out), premise


def ordered_first_argmin(text):
    """Kuzu: the first row per group of an ordered stream, without relying on
    the order in which collect() sees its input.

        WITH ... ORDER BY o1 [ASC|DESC], ..., on LIMIT L
        WITH g1, ..., collect(o_j)[1] AS a, ...      (Kuzu lists are 1-based)
    picks, per group, the order keys of the first row in the order (the
    query's intent; Kuzu's aggregate does not promise to keep its input
    order, so the original can return another row).  Each collected
    expression is one of the order keys, so the picked values are the
    lexicographically least key tuple of the group: computed key by key,
    keeping the rows that attain the best value of each key in turn.  Kuzu
    sorts NULL as the largest value: ASC puts it last (best = min, rows with
    NULL kept only when every row has it), DESC first (best = rows with NULL
    when any, else max).  The ORDER BY ... LIMIT stays in front, so the
    rows are the same top-L rows. Returns the text or None."""
    from .neo4j import _ident
    tokenize, render = _tok()
    parts = split_parts(text)
    if not parts or len(parts) < 2:
        return None
    v = r'[A-Za-z_]\w*'
    for i in range(len(parts) - 1):
        tokens = tokenize(parts[i])
        clauses = _top_level(tokens)
        if not clauses or clauses[-1][1] != 'WITH':
            continue
        body = tokens[clauses[-1][0] + 1:]
        order = next((k for k, t in enumerate(body) if t.kind == 'ident' and t.upper == 'ORDER'), None)
        if order is None:
            continue
        tail = _compact_token_spacing(render(body[order:]))
        mo = re.fullmatch(r'ORDER BY (?P<keys>.+?) LIMIT (?P<limit>\d+)', tail, re.S)
        if mo is None:
            continue
        keys = []
        for item in _items(tokenize(mo['keys'])):
            k = _compact_token_spacing(render(item))
            mk = re.fullmatch(r'(?P<e>.+?)(?: (?P<dir>ASC|DESC|ASCENDING|DESCENDING))?', k, re.I)
            keys.append((mk['e'], (mk['dir'] or 'ASC').upper().startswith('DESC')))
        nxt = _clauses(parts[i + 1])
        if not nxt or nxt[0][0] != 'WITH':
            continue
        group_items = _items(nxt[0][1][1:])
        groups, picks = [], []
        for item in group_items:
            it = _compact_token_spacing(render(item))
            mc = re.fullmatch(rf'collect\((?P<e>.+)\)\[1\] AS (?P<a>{v})', it, re.I)
            if mc:
                picks.append((mc['e'], mc['a']))
            elif re.fullmatch(v, it):
                groups.append(it)
            else:
                picks = None
                break
        if not picks or not groups:
            continue
        exprs = [e for e, _ in keys]
        if any(e not in exprs for e, _ in picks):
            continue
        # Each key as a column of the input rows.
        names = [f'cico_o{n}' for n in range(len(keys))]
        prefix = render(tokens[:clauses[-1][0] + 1]) + ' ' + render(body)
        stages = [f"WITH {', '.join(groups)}, " + ', '.join(f'{e} AS {n}' for (e, _), n in zip(keys, names)),
                  f"WITH {', '.join(groups)}, collect({{{', '.join(f'{n}: {n}' for n in names)}}}) AS cico_rows"]
        g = ', '.join(groups)
        for (e, desc), n in zip(keys, names):
            agg = (f'max(cico_r.{n})' if desc else f'min(cico_r.{n})')
            nulls = f'sum(CASE WHEN cico_r.{n} IS NULL THEN 1 ELSE 0 END)'
            keep = (f'(cico_n > 0 AND cico_r.{n} IS NULL) OR (cico_n = 0 AND cico_r.{n} = cico_b)' if desc else
                    f'(cico_b IS NULL AND cico_r.{n} IS NULL) OR cico_r.{n} = cico_b')
            stages.append(f'UNWIND cico_rows AS cico_r WITH {g}, cico_r')
            stages.append(f'WITH {g}, {agg} AS cico_b, {nulls} AS cico_n, collect(cico_r) AS cico_rows')
            stages.append(f'UNWIND cico_rows AS cico_r WITH {g}, cico_b, cico_n, cico_r WHERE {keep}')
            stages.append(f'WITH {g}, collect(cico_r) AS cico_rows')
        stages[-1] = f"WITH {', '.join(groups)}, collect(cico_r)[1] AS cico_first"
        stages.append(f"WITH {', '.join(groups)}, " +
                      ', '.join(f'cico_first.{names[exprs.index(e)]} AS {a}' for e, a in picks))
        rest = nxt[1:]
        tail_text = ' '.join(render(c) for _, c in rest)
        out = parts[:i] + [prefix] + stages + ([tail_text] if tail_text.strip() else []) + parts[i + 2:]
        return ' '.join(out)
    return None


def _reads_only(tokens, var):
    """True when every variable the expression reads is `var`."""
    from .neo4j import _ident
    words = {'AND', 'OR', 'XOR', 'NOT', 'IS', 'NULL', 'TRUE', 'FALSE', 'CASE', 'WHEN', 'THEN', 'ELSE', 'END',
             'IN', 'AS', 'STARTS', 'ENDS', 'WITH', 'CONTAINS', 'DISTINCT', 'INT64', 'INT32', 'DOUBLE', 'FLOAT',
             'STRING', 'BOOLEAN', 'INTEGER'}
    for k, t in enumerate(tokens):
        if t.kind not in ('ident', 'quoted') or (k and tokens[k - 1].text == '.'):
            continue
        if k + 1 < len(tokens) and tokens[k + 1].text in ('(', '{'):
            continue
        if t.kind == 'ident' and t.upper in words:
            continue
        if _ident(t) != var:
            return False
    return True


def collapse_keyed_product(text, primary_key):
    """Kuzu: a product-factored global aggregate over a primary-key anchor,
    as one projection of an OPTIONAL MATCH.

    product_factoring.py (after the arm stages read their per-anchor
    indexes) prints
        MATCH (v:L) WHERE v.pk = V AND C0 WITH v, a0 ...       arm stages:
        [MATCH (v) WHERE Ci WITH ..., ai ...]*                  re-matches of v
        WITH sum(E1) AS t, sum(E2) AS o2, ...                   global sums
        WITH <finals over t, o2, ...>                           empty handling
        <rest over the finals>
    The primary key admits at most one v, and every Ci reads only v, so the
    sums see one row (v exists and satisfies every Ci) or none.  Then
    OPTIONAL MATCH (v:L {pk: V}) WHERE C0 AND ... yields one row whose v is
    NULL exactly when the sums see none, and sum(E) = E on that row: when v
    is NULL, E must be NULL (Kuzu's sum of no rows), which holds for the
    null-propagating arithmetic over v's properties accepted below.  The
    finals are then simplified with the facts the WHERE gives on the
    present row (every `v.p > 0` / `v.p <> 0`) and NULL on the absent row:
      CASE WHEN (v.p = 0) THEN x ELSE y END      -> y     (p > 0: FALSE; absent: NULL)
      CASE WHEN t IS NULL OR t = 0 THEN NULL ELSE o END -> o
          (t a product of such counts: non-zero when present, NULL when
          absent, where o, null-propagating, is NULL as well)
      CASE WHEN t IS NULL THEN 0 ELSE t END      -> coalesce(t, 0)
    A final that does not simplify leaves the statement unchanged (the
    substituted text would be larger, and Kuzu plans every call).
    primary_key(label, property) -> bool.  Returns the text or None."""
    from .neo4j import _ident
    tokenize, render = _tok()
    parts = split_parts(text)
    if not parts or len(parts) < 4:
        return None
    first = _clauses(parts[0])
    if [w for w, _ in first] != ['MATCH', 'WITH']:
        return None
    match = first[0][1][1:]
    where = next((k for k, t in enumerate(match) if t.kind == 'ident' and t.upper == 'WHERE'), None)
    head = _compact_token_spacing(render(match[:where] if where is not None else match))
    node = re.fullmatch(r'\((?P<var>[A-Za-z_]\w*):(?P<label>[A-Za-z_]\w*)\)', head)
    if node is None or where is None:
        return None
    var, label = node['var'], node['label']
    key = value = None
    conditions = []

    def strip(text_):
        while text_.startswith('(') and text_.endswith(')') and _wrapped(tokenize(text_)):
            text_ = text_[1:-1]
        return text_

    for conjunct in _conjuncts(match[where + 1:]):
        compact = strip(_compact_token_spacing(render(conjunct)))
        eq = re.fullmatch(rf'{re.escape(var)}\.(?P<key>[A-Za-z_]\w*) = '
                          r'(?P<value>\$[A-Za-z_]\w*|-?\d+|\'[^\']*\')', compact)
        if key is None and eq is not None and primary_key(label, eq['key']):
            key, value = eq['key'], eq['value']
            continue
        if not _reads_only(conjunct, var):
            return None
        conditions.append(compact)
    if key is None:
        return None
    definitions = {}

    def define(projection_tokens):
        for item in _items(projection_tokens):
            if len(item) >= 3 and item[-2].kind == 'ident' and item[-2].upper == 'AS':
                alias, expression = _ident(item[-1]), item[:-2]
            elif len(item) == 1 and item[0].kind in ('ident', 'quoted'):
                alias, expression = _ident(item[0]), item
            else:
                return False
            text_ = _compact_token_spacing(render(expression))
            if text_ == alias:
                continue
            if re.search(r'\b(?:sum|count|min|max|avg|collect)\s*\(', text_, re.I):
                return False
            expression = tokenize(substitute(text_))
            if not _reads_only(expression, var):
                return False
            definitions[alias] = _compact_token_spacing(render(expression))
        return True

    def substitute(text_):
        tokens_ = tokenize(text_)
        out = []
        for k, t in enumerate(tokens_):
            name = _ident(t) if t.kind in ('ident', 'quoted') else None
            if (name in definitions and not (k and tokens_[k - 1].text == '.')
                    and not (k + 1 < len(tokens_) and tokens_[k + 1].text in ('(', '{'))):
                d = definitions[name]
                out.append(t.ws + (d if re.fullmatch(r'[\w.]+', d) else f'({d})'))
            else:
                out.append(t.ws + t.text)
        return _compact_token_spacing(''.join(out).strip())

    if body_distinct(first[1][1]) or not define(first[1][1][1:]):
        return None
    k = 1
    while k < len(parts):
        clauses = _clauses(parts[k])
        if [w for w, _ in clauses] != ['MATCH', 'WITH']:
            break
        body = clauses[0][1][1:]
        w = next((j for j, t in enumerate(body) if t.kind == 'ident' and t.upper == 'WHERE'), None)
        if w is None or _compact_token_spacing(render(body[:w])) != f'({var})':
            return None
        for conjunct in _conjuncts(body[w + 1:]):
            if not _reads_only(conjunct, var):
                return None
            conditions.append(strip(_compact_token_spacing(render(conjunct))))
        if body_distinct(clauses[1][1]) or not define(clauses[1][1][1:]):
            return None
        k += 1
    if k + 2 > len(parts):
        return None
    aggregate = _clauses(parts[k])
    finals = _clauses(parts[k + 1])
    if [w for w, _ in aggregate] != ['WITH'] or [w for w, _ in finals] != ['WITH'] or \
            body_distinct(aggregate[0][1]) or body_distinct(finals[0][1]):
        return None
    sums = {}
    for item in _items(aggregate[0][1][1:]):
        m = re.fullmatch(r'sum\((?P<arg>.+)\) AS (?P<alias>[A-Za-z_]\w*)', _compact_token_spacing(render(item)), re.I)
        if m is None or not _wrapped(tokenize('(' + m['arg'] + ')')):
            return None
        sums[m['alias']] = substitute(m['arg'])
    facts = set()
    for c in conditions:
        f = re.fullmatch(rf'{re.escape(var)}\.(?P<p>[A-Za-z_]\w*) (?P<op>>|<>) 0', c)
        if f:
            facts.add(f['p'])
    prop = rf'{re.escape(var)}\.(?P<p>[A-Za-z_]\w*)'

    def simplify(e):
        # CASE WHEN (v.p = 0) THEN x ELSE y END -> y, innermost first
        pattern = re.compile(rf'CASE WHEN \(?{prop} = 0\)? THEN (?P<x>[^()]*(?:\([^()]*\))?[^()]*?) '
                             rf'ELSE (?P<y>[\w.]+) END')
        while True:
            m = pattern.search(e)
            if m is None or m['p'] not in facts:
                break
            e = e[:m.start()] + m['y'] + e[m.end():]
        e = re.sub(r'\((?P<x>[\w.]+)\)', r'\g<x>', e)
        return e

    def null_propagating(e):
        """Arithmetic over v's properties only (and CASTs): NULL when v is NULL."""
        toks = tokenize(e)
        if not any(t.kind in ('ident', 'quoted') and _ident(t) == var for t in toks):
            return False
        allowed = {'CAST', 'AS', 'DOUBLE', 'INT64', 'FLOAT'}
        for j, t in enumerate(toks):
            if t.kind == 'ident' and t.upper not in allowed and _ident(t) != var and not (j and toks[j - 1].text == '.'):
                return False
            if t.kind == 'punct' and t.text not in ('(', ')', '*', '+', '-', '/', '.'):
                return False
        return True

    def positive_product(e):
        factors = [strip(f) for f in re.split(r'\s*\*\s*', strip(e).replace('(', ' ( ').replace(')', ' ) ')
                                             .replace(' ( ', '(').replace(' ) ', ')'))]
        names = re.findall(prop, e)
        flat = re.sub(r'[()\s]', '', e)
        return bool(names) and all(n in facts for n in names) and re.fullmatch(
            rf'(?:{re.escape(var)}\.\w+\*)*{re.escape(var)}\.\w+', flat) is not None

    sums = {a: simplify(e) for a, e in sums.items()}
    if not all(null_propagating(e) for e in sums.values()):
        return None
    out_items = []
    for item in _items(finals[0][1][1:]):
        compact = _compact_token_spacing(render(item))
        m = re.fullmatch(r'CASE WHEN \(?(?P<t>\w+) IS NULL\)? THEN 0 ELSE (?P=t) END AS (?P<alias>\w+)', compact)
        if m and m['t'] in sums:
            out_items.append(f"coalesce({sums[m['t']]}, 0) AS {m['alias']}")
            continue
        m = re.fullmatch(r'CASE WHEN \(\(?(?P<t>\w+) IS NULL\)? OR \(?(?P=t) = 0\)?\) THEN CAST\(NULL AS \w+\) '
                         r'ELSE (?P<o>\w+) END AS (?P<alias>\w+)', compact)
        if m and m['t'] in sums and m['o'] in sums and positive_product(sums[m['t']]):
            out_items.append(f"{sums[m['o']]} AS {m['alias']}")
            continue
        return None
    lookup = f'OPTIONAL MATCH ({var}:{label} {{{key}: {value}}})'
    if conditions:
        lookup += ' WHERE ' + ' AND '.join(f'({c})' for c in dict.fromkeys(conditions))
    return ' '.join([lookup + ' WITH ' + ', '.join(out_items)] + parts[k + 2:])


def body_distinct(with_tokens):
    """True for a `WITH DISTINCT` clause (token list starting at WITH)."""
    return len(with_tokens) > 1 and with_tokens[1].kind == 'ident' and with_tokens[1].upper == 'DISTINCT'


_AGGREGATE_CALL = re.compile(r'\b(?:count|sum|min|max|avg|collect|stdev\w*|percentile\w*)\s*\(', re.I)


def fill_pair_keyed(source):
    """True when a FILL REL source query yields one row per (source key,
    target key): its final RETURN groups by exactly its first two items
    (every other item aggregates), or is a DISTINCT of just those two.  The
    FILL then stores at most one relationship per ordered endpoint pair."""
    tokenize, render = _tok()
    tokens = tokenize(source)
    clauses = _top_level(tokens)
    returns = [i for i, w in clauses if w == 'RETURN']
    if not returns or any(w in ('UNION', 'WITH') and i > returns[-1] for i, w in clauses):
        return False
    body = tokens[returns[-1] + 1:]
    depth = 0
    for k, t in enumerate(body):
        if t.text in ('(', '[', '{'):
            depth += 1
        elif t.text in (')', ']', '}'):
            depth -= 1
        elif depth == 0 and t.kind == 'ident' and t.upper in ('ORDER', 'SKIP', 'LIMIT'):
            return False
    distinct = bool(body) and body[0].kind == 'ident' and body[0].upper == 'DISTINCT'
    items = [render(i) for i in _items(body[1:] if distinct else body)]
    keys = [k for k, item in enumerate(items) if not _AGGREGATE_CALL.search(item)]
    if keys != [0, 1]:
        return False
    return distinct and len(items) == 2 or len(items) > 2


def collapse_pair_groups(text, unique_pair):
    """`MATCH (a)-[e:T]->(b) [WHERE w] WITH a, b, max(e.p) AS x ...` at the
    start of a statement, when at most one T relationship joins an ordered
    pair (`unique_pair(T)` gives the premise, or None): the rows of the MATCH
    are its relationships, so each (a, b) group holds one row and
    min/max(e.p) is e.p (NULL for NULL), count(e) / count(*) is 1.  The
    grouping WITH becomes a projection with the same rows.
    Returns (text, premise) or None."""
    tokenize, render = _tok()
    tokens = tokenize(text)
    clauses = _top_level(tokens)
    if len(clauses) < 2 or clauses[0] != (0, 'MATCH') or clauses[1][1] != 'WITH':
        return None
    start, end = clauses[1][0], clauses[2][0] if len(clauses) > 2 else len(tokens)
    match = tokens[1:start]
    where = next((k for k, t in enumerate(match) if t.kind == 'ident' and t.upper == 'WHERE'), len(match))
    if any(t.kind == 'ident' and t.upper == 'USING' for t in match):
        return None
    pattern = _compact_token_spacing(render(match[:where]))
    v = r'[A-Za-z_]\w*'
    m = (re.fullmatch(rf'\((?P<a>{v})(?::{v})*\)-\[(?P<e>{v}):(?P<t>{v})\]->\((?P<b>{v})(?::{v})*\)', pattern) or
         re.fullmatch(rf'\((?P<b>{v})(?::{v})*\)<-\[(?P<e>{v}):(?P<t>{v})\]-\((?P<a>{v})(?::{v})*\)', pattern))
    if m is None or m['a'] == m['b']:
        return None
    body = tokens[start + 1:end]
    if body and body[0].kind == 'ident' and body[0].upper == 'DISTINCT':
        return None
    depth, stop = 0, len(body)
    for k, t in enumerate(body):
        if t.text in ('(', '[', '{'):
            depth += 1
        elif t.text in (')', ']', '}'):
            depth -= 1
        elif depth == 0 and t.kind == 'ident' and t.upper in PROJECTION_TAIL:
            stop = k
            break
    e = re.escape(m['e'])
    bare, out, changed = set(), [], False
    for item in _items(body[:stop]):
        compact = _compact_token_spacing(render(item))
        if re.fullmatch(v, compact):
            bare.add(compact)
            out.append(compact)
            continue
        x = re.fullmatch(rf'(?:min|max)\((?P<p>{e}\.{v})\) AS (?P<alias>{v})', compact, re.I)
        if x:
            out.append(f"{x['p']} AS {x['alias']}")
            changed = True
            continue
        x = re.fullmatch(rf'count\((?:\*|{e})\) AS (?P<alias>{v})', compact, re.I)
        if x:
            out.append(f"1 AS {x['alias']}")
            changed = True
            continue
        return None
    if not changed or bare != {m['a'], m['b']}:
        return None
    premise = unique_pair(m['t'])
    if not premise:
        return None
    pieces = [render(tokens[:start + 1]), ', '.join(out), render(body[stop:]), render(tokens[end:])]
    return ' '.join(x for x in pieces if x), premise


def restore_scan_hints(original, text):
    """Neo4j: put back the input's `USING SCAN v:L` hints, which the rewrite
    drops (they only steer the planner), on the output MATCH that first
    names (v:L): v must be unbound before that clause and unhinted in it, so
    the hint is valid there and it leaves the result unchanged.
    Returns (text, [v:L]) or None."""
    from .statements import strip_comments
    tokenize, render = _tok()
    src = tokenize(strip_comments(original))
    hints = []
    for i in range(len(src) - 4):
        if src[i].kind == 'ident' and src[i].upper == 'USING' and src[i + 1].kind == 'ident' \
                and src[i + 1].upper == 'SCAN' and src[i + 2].kind == 'ident' and src[i + 3].text == ':' \
                and src[i + 4].kind == 'ident':
            hints.append((src[i + 2].text, src[i + 4].text))
    if not hints:
        return None
    tokens = tokenize(text)
    clauses = _top_level(tokens)
    bounds = [i for i, _ in clauses] + [len(tokens)]
    inserts, done = [], set()
    for n, (start, word) in enumerate(clauses):
        if word != 'MATCH':
            continue
        end, depth, stop, hinted = bounds[n + 1], 0, bounds[n + 1], set()
        for j in range(start + 1, end):
            u = tokens[j]
            if u.text in ('(', '[', '{'):
                depth += 1
            elif u.text in (')', ']', '}'):
                depth -= 1
            elif depth == 0 and u.kind == 'ident' and u.upper in ('WHERE', 'USING'):
                stop = min(stop, j)
                if u.upper == 'USING' and j + 2 < end:
                    hinted.add(tokens[j + 2].text)
        before = {t.text for t in tokens[:start] if t.kind in ('ident', 'quoted')}
        for v, label in hints:
            if (v, label) in done or v in hinted or v in before:
                continue
            if any(tokens[j].text == '(' and tokens[j + 1].text == v and tokens[j + 2].text == ':'
                   and tokens[j + 3].text == label for j in range(start + 1, stop - 3)):
                inserts.append((stop, v, label))
                done.add((v, label))
    if not inserts:
        return None
    for stop, v, label in sorted(inserts, reverse=True):
        tokens[stop:stop] = tokenize(f' USING SCAN {v}:{label}')
        tokens[stop].ws = ' '
    return render(tokens), [f'{v}:{label}' for _, v, label in inserts]



def drop_never_null_guards(text, never_null, nonnegative=None):
    """`CASE WHEN v.p IS NULL THEN d ELSE v.p END` -> `v.p` when
    `never_null(label, p)` holds for a label v carries in a node pattern of
    the statement: the guard's THEN branch is unreachable.
    Returns (text, [label.p]) or None."""
    v = r'[A-Za-z_]\w*'
    # Every label a variable is written with, in any node pattern: a
    # multi-label pattern (a Kuzu table union) needs the column never NULL in
    # each table. A label expression other than `:A:B` makes it unknown.
    labels, unknown = {}, set()
    for m in re.finditer(rf'\(\s*(?P<v>{v})\s*:(?P<l>[^)\[{{]*)', text):
        expr = m['l'].strip()
        names = [x.strip() for x in expr.split(':')]
        if not all(re.fullmatch(v, x) for x in names):
            unknown.add(m['v'])
            continue
        labels.setdefault(m['v'], set()).update(names)
    used = []

    def replacing(holds):
        def repl(m):
            names = labels.get(m['v'])
            if names and m['v'] not in unknown and all(holds(label, m['p']) for label in names):
                used.extend(f"{label}.{m['p']}" for label in names)
                return f"{m['v']}.{m['p']}"
            return m.group()
        return repl

    guard = re.compile(rf'CASE\s+WHEN\s+\(?\s*(?P<v>{v})\.(?P<p>{v})\s+IS\s+NULL\s*\)?\s+THEN\s+'
                       rf'(?:-?\d+(?:\.\d+)?|NULL)\s+ELSE\s+(?P=v)\.(?P=p)\s+END', re.I)
    out = guard.sub(replacing(never_null), text)
    if nonnegative is not None:
        # `CASE WHEN v.p > 0 THEN v.p ELSE 0 END` is v.p for a non-NULL v.p >= 0
        positive = re.compile(rf'CASE\s+WHEN\s+\(?\s*(?P<v>{v})\.(?P<p>{v})\s*>\s*0\s*\)?\s+THEN\s+'
                              rf'(?P=v)\.(?P=p)\s+ELSE\s+0\s+END', re.I)
        out = positive.sub(replacing(nonnegative), out)
    return (out, sorted(set(used))) if used else None



def fill_node_values(source):
    """The value items (after the key) of a node FILL source's final RETURN,
    as text; None when they cannot be read."""
    tokenize, render = _tok()
    tokens = tokenize(source)
    returns = [i for i, w in _top_level(tokens) if w == 'RETURN']
    if not returns:
        return None
    body = tokens[returns[-1] + 1:]
    if body and body[0].kind == 'ident' and body[0].upper == 'DISTINCT':
        return None
    if any(t.kind == 'ident' and t.upper in ('ORDER', 'SKIP', 'LIMIT') for t in body):
        return None
    items = [_compact_token_spacing(render(i)) for i in _items(body)]
    return items[1:] if len(items) > 1 else None


def fill_public_row_count(fill):
    """Public FILL column equal to the source row count of each group.

    COUNT(*) is a row count by definition. COUNT(<bare variable>) is the same
    count when the source has no OPTIONAL MATCH, because every matched
    variable is non-NULL on every witness row. This mirrors the compiler's
    public-row-count check and lets generated queries avoid CICO's private
    ``__neug_fill_state_n_rows_*`` carrier when a public count exists.
    """
    if re.search(r'\bOPTIONAL\b', fill.source, re.I):
        return None
    values = fill_node_values(fill.source)
    if values is None or len(values) != len(fill.columns):
        return None
    ident = r'(?:`[^`]+`|[A-Za-z_][A-Za-z0-9_]*)'
    for column, value in zip(fill.columns, values):
        if re.fullmatch(rf'count\s*\(\s*(?:\*|{ident})\s*\)', value, re.I):
            return column
    return None


def replace_state_guards_with_public_counts(text, public_counts):
    """Replace private FILL presence guards with public row-count columns.

    ``public_counts`` maps each state column to a FILL column whose value is
    the same per-group source row count (see fill_public_row_count). Only the
    canonical ``v.<state> > 0`` guard is changed; other uses remain private
    and keep the conservative safety guard.
    """
    ident = r'(?:`[^`]+`|[A-Za-z_][A-Za-z0-9_]*)'
    out, used = text, []
    for state, public in public_counts.items():
        guard = re.compile(
            rf'(?P<var>{ident})\s*\.\s*(?:`{re.escape(state)}`|{re.escape(state)})'
            rf'\s*>\s*0\b', re.I)

        def replace(match):
            used.append(f'{match["var"]}.{public}')
            return f'{match["var"]}.{public} > 0'

        out = guard.sub(replace, out)
    return (out, sorted(set(used))) if used else None


def push_reusable_aggregate_threshold(text, fills, state_columns):
    """Push a reusable aggregate threshold in front of later scans.

    Recognises CICO's ``MATCH anchor [state guard] WITH anchor, value AS alias
    WITH anchor, alias WHERE alias > $bound tail`` shape. The value predicate
    moves to the first MATCH so the target can reject rows before later scans
    and sorts. The private state guard is removed.

    The guard must belong to the FILL that defines the value
    (``state_columns`` maps each state column to its FILL's value columns),
    and the value expression is kept as written, so a present group whose
    value is NULL still reads as the query's default. A missing group may
    hold a default instead of NULL, so for a bound that is not positive the
    replacement asks the graph whether the group exists. That test is exact
    only when the defining FILL's source is one unfiltered edge, so other
    sources are not rewritten.
    """
    ident = r'[A-Za-z_][A-Za-z0-9_]*'
    value_expr = (
        rf'(?:(?P=node)\.{ident}|'
        rf'CASE WHEN \(*(?P=node)\.{ident} IS NOT NULL\)* '
        rf'THEN (?P=node)\.{ident} ELSE toFloat\(0\) END)'
    )
    pattern = (
        rf'^MATCH \((?P<node>{ident}):(?P<label>{ident})\) '
        rf'WHERE \(*(?P=node)\.(?P<state>{re.escape(STATE_ROW_COUNT_PREFIX)}[A-Za-z0-9_]+) > 0\)* '
        rf'WITH (?P=node), (?P<value>{value_expr}) AS (?P<alias>{ident}) '
        rf'WITH (?P=node), (?P=alias) WHERE \(*(?P=alias) > toFloat\(\$(?P<bound>{ident})\)\)* '
        rf'(?P<tail>MATCH .+)$'
    )
    match = re.fullmatch(pattern, _compact_token_spacing(text), re.I)
    if match is None:
        return None
    p = match.groupdict()
    node, label, bound = p['node'], p['label'], p['bound']
    column = re.search(rf'\b{re.escape(node)}\.(?P<column>{ident})', p['value'])['column']
    ref = f'{node}.{column}'
    if p['value'] == ref:
        condition = f'{ref} > toFloat(${bound})'
    elif re.fullmatch(rf'CASE WHEN \(*{re.escape(ref)} IS NOT NULL\)* THEN {re.escape(ref)} '
                      r'ELSE toFloat\(0\) END', p['value']):
        # CASE ... END > bound, with one read of the column.
        condition = f'coalesce({ref}, toFloat(0)) > toFloat(${bound})'
    else:
        return None
    if column not in (state_columns.get(p['state']) or {}):
        return None
    from .statements import parse_fill
    defining = [fill for texts in fills.values() for fill in map(parse_fill, texts)
                if fill is not None and fill.table.upper() == label.upper()
                and column in fill.columns]
    if len(defining) != 1:
        return None
    edge = re.fullmatch(
        rf'MATCH \((?P<left>{ident})(?::(?P<left_label>{ident}))?\) ?'
        rf'(?P<into><?)-\[(?:{ident})?:(?P<rel>{ident})\]-(?P<out>>?) ?'
        rf'\((?P<right>{ident})(?::(?P<right_label>{ident}))?\) '
        rf'RETURN (?P<key>{ident})\.{ident}, .+',
        _compact_token_spacing(defining[0].source))
    if edge is None or (edge['into'] and edge['out']) or \
            re.search(r'\b(?:MATCH|WHERE|WITH|OPTIONAL|UNION)\b', edge.group()[len('MATCH'):], re.I):
        return None
    if edge['key'] == edge['right'] and (edge['right_label'] or '').upper() == label.upper():
        other = edge['left_label']
        arrow = ('<-', '-') if edge['out'] else ('-', '->') if edge['into'] else ('-', '-')
    elif edge['key'] == edge['left'] and (edge['left_label'] or '').upper() == label.upper():
        other = edge['right_label']
        arrow = ('<-', '-') if edge['into'] else ('-', '->') if edge['out'] else ('-', '-')
    else:
        return None
    if edge['left'] == edge['right']:
        return None
    witness = f'({node}){arrow[0]}[:{edge["rel"]}]{arrow[1]}({":" + other if other else ""})'
    return (f'MATCH ({node}:{label}) '
            f'WHERE {condition} '
            f'AND (toFloat(${bound}) > 0 OR EXISTS {{ MATCH {witness} }}) '
            f'WITH {node}, {p["value"]} AS {p["alias"]} {p["tail"]}')
