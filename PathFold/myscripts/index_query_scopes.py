"""Lexical boundaries for independent top-level UNION query branches.

These spans preserve the original operators and text. They are not a binder:
callers must independently prove each branch and reject unsupported scopes.
"""

if __package__:
    from .enumerate_bi_history import cypher_tokens
else:
    from enumerate_bi_history import cypher_tokens


def union_branches(query):
    """Return branch spans and exact UNION/UNION ALL separator spans.

    Delimiter matching, quoted identifiers, literals and comments are handled
    before inspecting keywords. UNION inside a nested scope is never treated
    as a separator of the outer query.
    """
    significant, stack, offset = [], [], 0
    for kind, value in cypher_tokens(query):
        begin, offset = offset, offset + len(value)
        if kind in ('space', 'comment'):
            continue
        if value in (')', ']', '}'):
            if not stack or stack.pop() != {')': '(', ']': '[', '}': '{'}[value]:
                raise ValueError('Unbalanced Cypher delimiters')
        significant.append((kind, value, begin, offset, len(stack)))
        if value in ('(', '[', '{'):
            stack.append(value)
    if stack:
        raise ValueError('Unbalanced Cypher delimiters')
    branches, separators, start = [], [], 0
    for i, (kind, value, begin, end, depth) in enumerate(significant):
        if (depth or kind != 'word' or value.upper() != 'UNION' or
                (i and significant[i - 1][1].upper() in ('.', '$', 'AS'))):
            continue
        all_rows = (i + 1 < len(significant) and significant[i + 1][0] == 'word'
                    and significant[i + 1][1].upper() == 'ALL')
        if all_rows:
            end = significant[i + 1][3]
        if not any(t[2] >= start and t[2] < begin for t in significant):
            raise ValueError('UNION requires a nonempty preceding branch')
        branches.append({'begin': start, 'end': begin})
        separators.append({'begin': begin, 'end': end, 'all': all_rows})
        start = end
    if separators and not any(t[2] >= start for t in significant):
        raise ValueError('UNION requires a nonempty final branch')
    branches.append({'begin': start, 'end': len(query)})
    if separators:
        for i, (_, value, begin, _, depth) in enumerate(significant):
            if not depth and value == ';' and (i != len(significant) - 1 or begin < start):
                raise ValueError('UNION branches cannot contain separate statements')
    return branches, separators
