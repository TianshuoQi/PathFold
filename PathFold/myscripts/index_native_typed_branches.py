"""Partition native FILL keys in their original typed MATCH declarations.

The final label predicate alone cannot narrow a bound union node for FILL's
single-table endpoint contract. A branch may push its table restriction to a
key's MATCH only while every intervening projection retains that graph object.
This preserves complete aggregate groups, DISTINCT identities and bag rows;
it never partitions by a scalar primary key shared by different node tables.
"""
if __package__:
    from .rewrite_index_query import ident, query_stages, tokens
else:
    from rewrite_index_query import ident, query_stages, tokens


def _name(expression):
    parsed = tokens(expression)
    return (parsed[0]['normalized'][1] if len(parsed) == 1 and
            parsed[0]['normalized'][0] == 'name' else None)


def _input_name(stage, output):
    matches = [item for item in stage['items']
               if (item.get('alias') or _name(item['expression'])) == output]
    if len(matches) > 1:
        raise ValueError('Native typed branch has an ambiguous graph-key alias')
    if not matches:
        if any(item['expression'].strip() == '*' for item in stage['items']):
            return output
        return None
    original = _name(matches[0]['expression'])
    if original is None:
        raise ValueError('Native typed branch requires graph-key identity through every projection')
    return original


def _match_edits(source, begin, end, binding, label):
    parsed = [t for t in tokens(source) if begin <= t['begin'] < end]
    edits, clause, optional, required = [], None, False, 0
    for i, token in enumerate(parsed):
        if token['depth'] == 0 and token['normalized'][0] == 'keyword':
            previous = clause
            clause = token['normalized'][1]
            if clause == 'MATCH':
                optional = previous == 'OPTIONAL'
        if (clause != 'MATCH' or token['depth'] != 0 or token['text'] != '(' or
                i + 2 >= len(parsed) or parsed[i + 1]['normalized'] != ('name', binding)):
            continue
        j, declared = i + 2, []
        while j + 1 < len(parsed) and parsed[j]['text'] == ':':
            if parsed[j + 1]['normalized'][0] != 'name':
                raise ValueError('Unsupported native typed-branch node label')
            declared.append(parsed[j + 1]['normalized'][1])
            j += 2
        if j >= len(parsed) or parsed[j]['text'] not in (')', '{'):
            raise ValueError('Unsupported native typed-branch node declaration')
        if declared and label not in declared:
            raise ValueError('Native typed branch label is outside the source key domain')
        edits.append((parsed[i + 1]['end'], parsed[j]['begin'], ':' + ident(label)))
        required += not optional
    return edits, required


def partition_source_graph_keys(source, key_expressions, domains, labels):
    """Return one proved source-table partition and its lexical lineage proof."""
    if not (len(key_expressions) == len(domains) == len(labels)):
        raise ValueError('Native typed branch key domains differ in arity')
    stages = query_stages(source)
    if not stages or stages[-1]['keyword'] != 'RETURN':
        raise ValueError('Native typed branch requires a final RETURN')
    if any(t['depth'] == 0 and t['normalized'] in
           (('keyword', 'LIMIT'), ('keyword', 'SKIP')) for t in tokens(source)):
        raise ValueError('Native typed branch cannot push a key partition across SKIP or LIMIT')
    edits, proof = {}, []
    for expression, domain, label in zip(key_expressions, domains, labels):
        if label not in domain:
            raise ValueError('Native typed branch label is outside the declared key domain')
        binding = _name(expression)
        if binding is None:
            raise ValueError('Native typed branch requires direct graph-key outputs')
        lineage, declarations = [], 0
        for number in range(len(stages) - 1, -1, -1):
            stage = stages[number]
            begin = stages[number - 1]['tail'] if number else 0
            found, required = _match_edits(source, begin, stage['projection'], binding, label)
            declarations += len(found)
            for first, last, replacement in found:
                if (first, last) in edits and edits[first, last] != replacement:
                    raise ValueError('Native typed branch gives one graph key incompatible table labels')
                edits[first, last] = replacement
            lineage.append({'query_part': number, 'binding': binding,
                            'match_declarations': len(found)})
            previous = _input_name(stages[number - 1], binding) if number else None
            if previous is None:
                if not found or not required:
                    raise ValueError('Native typed branch needs source graph-key lineage from a required MATCH')
                break
            binding = previous
        if not declarations:
            raise ValueError('Native typed branch has no source MATCH declaration')
        proof.append({'output_expression': expression, 'label': label,
                      'declared_domain': list(domain), 'lineage': lineage})
    for (begin, end), replacement in sorted(edits.items(), reverse=True):
        source = source[:begin] + replacement + source[end:]
    return source, {'kind': 'source_graph_key_table_partition_v1', 'keys': proof,
                    'preserves_graph_identity_through_projections': True,
                    'preserves_complete_groups_distinct_and_bag': True,
                    'numeric_primary_keys_used_for_partition': False}
