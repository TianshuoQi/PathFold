"""Conservative isolation check before adding hypothetical row/ref graph types.

The original query must not acquire new matches from the virtual catalog. This
is deliberately a supported-syntax gate, not a general Cypher type inference
engine. It checks every original stage, including stages left unchanged.
"""

if __package__:
    from .enumerate_bi_history import cypher_tokens
    from .index_query_scopes import union_branches
else:
    from enumerate_bi_history import cypher_tokens
    from index_query_scopes import union_branches


def ensure_catalog_isolation(query):
    """Return isolation evidence, or raise ValueError for an unproved pattern.

    Every relationship must name a base type. A fresh unlabeled node is allowed
    as an endpoint of a positive-length typed relationship or a zero-length
    component anchored to a typed/carried base node. An isolated
    unlabeled node must refer to a graph binding still carried in this scope.
    EXISTS and top-level UNION branches are checked independently. CALL and graph-valued
    subqueries remain unsupported. A correlated isolated node needs a separate
    domain proof; a positive typed edge establishes its endpoints' base domain.
    """
    branches, separators = union_branches(query)
    if separators:
        evidence = [ensure_catalog_isolation(query[branch['begin']:branch['end']])
                    for branch in branches]
        return {'safe': True, 'union_branches': evidence,
                'union_all': [separator['all'] for separator in separators],
                'rule': 'independent base-domain proof in every UNION branch'}
    ts = [(kind, value) for kind, value in cypher_tokens(query)
          if kind not in ("space", "comment")]
    pairs, depths, stack = {}, [], []
    for i, (_, value) in enumerate(ts):
        depths.append(len(stack))
        if value in ("(", "[", "{"):
            stack.append(i)
        elif value in (")", "]", "}"):
            if not stack or ts[stack[-1]][1] != {")": "(", "]": "[", "}": "{"}[value]:
                raise ValueError("Catalog isolation: unbalanced query delimiters")
            begin = stack.pop()
            pairs[begin], pairs[i] = i, begin
    if stack:
        raise ValueError("Catalog isolation: unbalanced query delimiters")

    # Check a nested EXISTS in its own scope before replacing it by a scalar
    # placeholder for the outer scope walk. Never import its local bindings
    # into the outer MATCH/WITH domain. Independent checking deliberately
    # rejects isolated untyped correlated nodes instead of guessing their scope.
    nested, rewritten, i = [], [], 0
    while i < len(ts):
        kind, value = ts[i]
        if (kind == 'word' and value.upper() == 'EXISTS' and
                (i == 0 or ts[i - 1][1] != '.') and i + 1 < len(ts) and ts[i + 1][1] == '{'):
            end = pairs[i + 1]
            inner = ts[i + 2:end]
            if not inner or inner[0][0] != 'word' or inner[0][1].upper() != 'MATCH':
                raise ValueError('Catalog isolation: EXISTS requires an explicit MATCH scope')
            nested.append(ensure_catalog_isolation(' '.join(text for _, text in inner)))
            rewritten.append(('word', 'true'))
            i = end + 1
        else:
            rewritten.append(ts[i])
            i += 1
    if nested:
        outer = ensure_catalog_isolation(' '.join(text for _, text in rewritten))
        return {**outer, 'exists_scopes': nested,
                'rule': 'independent typed EXISTS scopes and original outer scope domains'}

    def word(i, values):
        return (0 <= i < len(ts) and ts[i][0] == "word"
                and ts[i][1].upper() in values
                and (i == 0 or ts[i-1][1] not in (".", "$")))

    def name(i):
        if not 0 <= i < len(ts):
            return None
        kind, value = ts[i]
        if kind == "word":
            return value
        if value.startswith("`"):
            return value[1:-1].replace("``", "`")
        return None

    def node(begin):
        end = pairs[begin]
        binding = name(begin + 1)
        at = begin + 2 if binding is not None else begin + 1
        labeled = at < end and ts[at][1] == ":" and name(at + 1) is not None
        # Parenthesized patterns, shortestPath and other wrappers need their
        # own binder-derived domain proof; do not guess a node declaration.
        if at < end and ts[at][1] not in (":", "{"):
            raise ValueError("Catalog isolation: unsupported node-pattern syntax")
        return binding, labeled

    for i in range(len(ts)):
        if word(i, {"CALL", "UNION"}):
            raise ValueError("Catalog isolation: CALL/UNION scope requires a separate domain proof")
        if depths[i] != 0 and word(i, {"MATCH"}):
            raise ValueError("Catalog isolation: nested MATCH scope requires a separate domain proof")
        if word(i, {"EXISTS", "COUNT", "COLLECT"}) and i + 1 < len(ts) and ts[i+1][1] == "{":
            raise ValueError("Catalog isolation: graph subquery scope requires a separate domain proof")

    connected, relationship_nodes, relation_brackets, zero_pairs = set(), set(), set(), set()
    relationship_count = 0
    for left, (_, value) in enumerate(ts):
        if value != ")":
            continue
        j = left + 1
        if j < len(ts) and ts[j][1] == "<":
            j += 1
        if j >= len(ts) or ts[j][1] != "-":
            continue
        j += 1
        bracket = j if j < len(ts) and ts[j][1] == "[" else None
        if bracket is not None:
            j = pairs[bracket] + 1
        if j >= len(ts) or ts[j][1] != "-":
            continue
        j += 1
        if j < len(ts) and ts[j][1] == ">":
            j += 1
        if j >= len(ts) or ts[j][1] != "(":
            continue
        first, last = pairs[left], j
        relationship_nodes.update((first, last))
        if bracket is None:
            raise ValueError("Catalog isolation: untyped relationships can match virtual reference edges")
        relation_brackets.add(bracket)
        end = pairs[bracket]
        top = [i for i in range(bracket + 1, end) if depths[i] == depths[bracket] + 1]
        if not any(ts[i][1] == ":" and name(i + 1) is not None for i in top):
            raise ValueError("Catalog isolation: untyped relationships can match virtual reference edges")
        zero_length = False
        for i in top:
            if ts[i][1] == "*":
                digits, at = "", i + 1
                while at < end and ts[at][1].isdigit():
                    digits += ts[at][1]
                    at += 1
                zero_length = bool(digits) and int(digits) == 0
        if zero_length:
            zero_pairs.add((first, last))
        else:
            connected.update((first, last))
        relationship_count += 1

    known, match_nodes, proved_zero = set(), set(), set()

    def anchored(begin, bindings):
        binding, labeled = node(begin)
        return labeled or begin in connected or binding in bindings

    def prove_predicate_pair(pair, bindings):
        if not any(anchored(begin, bindings) for begin in pair):
            raise ValueError("Catalog isolation: zero-length recursion has no typed or carried endpoint anchor")
        proved_zero.add(pair)

    boundaries = {"MATCH", "OPTIONAL", "WHERE", "WITH", "RETURN", "UNWIND", "ORDER", "LIMIT", "SKIP"}
    i = 0
    while i < len(ts):
        if word(i, {"CALL", "UNION"}):
            raise ValueError("Catalog isolation: CALL/UNION scope requires a separate domain proof")
        if word(i, {"MATCH"}):
            if depths[i] != 0:
                raise ValueError("Catalog isolation: nested MATCH scope requires a separate domain proof")
            j = i + 1
            declarations = []
            while j < len(ts) and not (depths[j] == 0 and word(j, boundaries)):
                if depths[j] == 0 and ts[j][1] == "(":
                    node(j)
                    match_nodes.add(j)
                    declarations.append(j)
                    j = pairs[j] + 1
                elif depths[j] == 0 and name(j) and j + 1 < len(ts) and ts[j+1][1] == "(":
                    raise ValueError("Catalog isolation: wrapped path patterns require a separate domain proof")
                else:
                    j += 1
            # MATCH patterns are conjunctive. A positive base-edge path or a
            # base label restricts its endpoints to base nodes. For a zero-length
            # path the endpoints coincide, so that domain can propagate from
            # either end through the whole conjunction, including aliases used
            # in several comma-separated patterns.
            domains = set(known)
            for begin in declarations:
                binding, _ = node(begin)
                if binding and anchored(begin, domains):
                    domains.add(binding)
            local_pairs = {pair for pair in zero_pairs
                           if pair[0] in declarations and pair[1] in declarations}
            safe_positions = set()
            changed = True
            while changed:
                changed = False
                for pair in local_pairs:
                    if any(begin in safe_positions or anchored(begin, domains) for begin in pair):
                        for begin in pair:
                            binding, _ = node(begin)
                            if begin not in safe_positions:
                                safe_positions.add(begin)
                                changed = True
                            if binding and binding not in domains:
                                domains.add(binding)
                                changed = True
                        proved_zero.add(pair)
            for begin in declarations:
                if not (begin in safe_positions or anchored(begin, domains)):
                    if any(begin in pair for pair in local_pairs):
                        raise ValueError("Catalog isolation: zero-length recursion has no typed or carried endpoint anchor")
                    raise ValueError("Catalog isolation: fresh isolated unlabeled node can match virtual rows")
            known.update(binding for begin in declarations if (binding := node(begin)[0]))
            i = j
            continue
        if depths[i] == 0 and word(i, {"WITH"}):
            # Retain only simple graph-variable projections (including renames).
            # Scalar expressions aliased to an old name must not retain its type.
            carried, item, j = set(), [], i + 1
            if word(j, {"DISTINCT"}):
                j += 1

            def carry(indices):
                if len(indices) == 1 and ts[indices[0]][1] == "*":
                    carried.update(known)
                elif indices and name(indices[0]) in known:
                    if len(indices) == 1:
                        carried.add(name(indices[0]))
                    elif len(indices) == 3 and word(indices[1], {"AS"}) and name(indices[2]):
                        carried.add(name(indices[2]))

            while j < len(ts) and not (depths[j] == 0 and word(j, boundaries)):
                if depths[j] == 0 and ts[j][1] == ",":
                    carry(item)
                    item = []
                else:
                    item.append(j)
                j += 1
            carry(item)
            # Zero-length pattern predicates inside the projection may refer
            # to the input scope; do not let output aliases prove their domain.
            for pair in zero_pairs - proved_zero:
                if i < pair[0] < j:
                    prove_predicate_pair(pair, known)
            known = carried
            i = j
            continue
        for pair in zero_pairs - proved_zero:
            if pair[0] == i:
                prove_predicate_pair(pair, known)
        i += 1
    if zero_pairs - proved_zero:
        raise ValueError("Catalog isolation: nested zero-length pattern has no proved scope")
    # Pattern predicates are safe only through their explicit typed edges.
    # A graph-pattern list comprehension could introduce a fresh local scope;
    # the current renderer does not establish that scope's domains.
    for i, (_, value) in enumerate(ts):
        if value == "[" and i not in relation_brackets:
            end = pairs[i]
            possible_node_comprehension = (i + 1 < end and ts[i+1][1] == "("
                                           and any(ts[j][1] == "|" for j in range(i+1, end)))
            if possible_node_comprehension or any(begin > i and begin < end for begin in relationship_nodes):
                raise ValueError("Catalog isolation: pattern comprehension requires a separate domain proof")
    return {"safe": True, "scope": "all original query stages before virtual catalog additions",
            "typed_relationship_patterns": relationship_count, "match_node_patterns": len(match_nodes),
            "rule": "typed relationships and typed/carried isolated nodes; conservative scope gate"}
