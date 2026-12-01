#!/usr/bin/env python3
"""Document enumerated logical candidates as native FILL builds, without deployment.

The optional validator runs each build in a disposable, empty schema fixture.
Runtime '-rows' selections are explicitly mapped back to logical candidates;
their measured costs do not transfer to this different physical representation.
"""
import argparse
from collections import Counter, defaultdict
import hashlib
from itertools import product
import json
from pathlib import Path
import resource
import subprocess

import yaml

if __package__:
    from .enumerate_bi_history import validate_candidate_parameter_independence
    from .rewrite_index_query import decode, ident, query_stages, tokens
    from .estimate_bi_index_costs import catalog_properties
    from .index_native_presence import count_presence
    from .index_native_typed_branches import partition_source_graph_keys
else:
    from enumerate_bi_history import validate_candidate_parameter_independence
    from rewrite_index_query import decode, ident, query_stages, tokens
    from estimate_bi_index_costs import catalog_properties
    from index_native_presence import count_presence
    from index_native_typed_branches import partition_source_graph_keys


KINDS = {0: 'Projection', 1: 'GroupedAggregate', 2: 'Aggregate',
         3: 'Existence', 4: 'EndpointMapping', 5: 'ComputationPrefix'}


def cypher_type(spec):
    if 'primitive_type' in spec:
        return {'DT_SIGNED_INT64': 'INT64', 'DT_SIGNED_INT32': 'INT32',
                'DT_DOUBLE': 'DOUBLE', 'DT_FLOAT': 'FLOAT', 'DT_BOOL': 'BOOL'}[spec['primitive_type']]
    if 'string' in spec:
        return 'STRING'
    return 'DATE' if 'date' in spec['temporal'] else 'TIMESTAMP'


def schema_commands(schema, projections):
    commands = []
    for node in schema['schema']['vertex_types']:
        fields = [ident(p['property_name']) + ' ' + cypher_type(p['property_type']) for p in node['properties']]
        fields.append('PRIMARY KEY(' + ','.join(ident(k) for k in node['primary_keys']) + ')')
        commands.append('CREATE NODE TABLE ' + ident(node['type_name']) + '(' + ','.join(fields) + ');')
    for rel in schema['schema']['edge_types']:
        fields = ['FROM ' + ident(p['source_vertex']) + ' TO ' + ident(p['destination_vertex'])
                  for p in rel['vertex_type_pair_relations']]
        fields += [ident(p['property_name']) + ' ' + cypher_type(p['property_type']) for p in rel.get('properties', [])]
        commands.append('CREATE REL TABLE ' + ident(rel['type_name']) + '(' + ','.join(fields) + ');')
    for p in projections:
        commands.append('ALTER TABLE ' + ident(p['relationship_type']) + ' ADD IF NOT EXISTS ' +
                        ident(p['property']) + ' ' + p['type'] + ';')
    return commands


def final_projection(cypher):
    cypher = cypher.strip().rstrip(';')
    stage = query_stages(cypher)[-1]
    if stage['keyword'] != 'RETURN' or cypher[stage['tail']:].strip():
        raise ValueError('Expected a final RETURN without ORDER/LIMIT')
    return cypher, stage


def render_candidate(candidate, primary_keys):
    cid = candidate['id']
    suffix = cid.removeprefix('I-')
    nodes = {n['binding']: n for n in candidate['nodes']}
    key_nodes = [nodes[k] for k in candidate['keys']]
    domains = [n['labels'] for n in key_nodes]
    source, stage = final_projection(candidate['source_query'])
    items = stage['items']
    arity = len(key_nodes)
    if len(items) != arity + len(candidate['columns']):
        raise ValueError('Source projection differs from candidate keys/columns: ' + cid)
    kind = candidate['storage']['kind']
    presence_proof = count_presence(candidate)
    if (kind == 'vertex' and arity != 1) or (kind != 'vertex' and arity != 2):
        raise ValueError('Unsupported native carrier arity: ' + cid)
    branches = []
    # Keyed maintenance must bind both endpoints of a recursive set to their
    # physical tables, including zero-hop matches across overlapping ID domains.
    recursive_pair = (candidate.get('kind') == 4 and kind == 'derived_edge'
                      and arity == 2 and not candidate['columns'])
    for labels in product(*domains):
        branch_source, branch_stage, typed_partition = source, stage, None
        if (candidate['columns'] or recursive_pair) and any(len(d) > 1 for d in domains):
            # Source-maintained FILL takes the single-table endpoint route.
            # Prove that each graph key survives every projection before
            # narrowing its required source MATCH. Within that single table,
            # primary keys retain graph identity without another WITH stage.
            branch_source, typed_partition = partition_source_graph_keys(
                source, [item['expression'] for item in items[:arity]], domains, labels)
            _, branch_stage = final_projection(branch_source)
        columns = ['iv_' + suffix + '_v' + str(i) for i in range(len(candidate['columns']))]
        values = [item['expression'] for item in items[arity:]]
        keys = [item['expression'] + '.' + ident(primary_keys[label]) for label, item in zip(labels, items)]
        internal_endpoints = kind == 'derived_edge' and not candidate['columns'] and not recursive_pair
        if internal_endpoints:
            # Preserve typed graph identities into property-free FILL. The
            # existing AP writer can reserve exact CSR degrees in one batch;
            # projecting primary IDs unnecessarily takes the growing-CSR path.
            keys = [item['expression'] for item in items[:arity]]
        prefix = branch_source[:branch_stage['projection']]
        distinct = 'DISTINCT ' if stage['distinct'] else ''
        if any(len(d) > 1 for d in domains) and typed_partition is None:
            # Keep typed graph keys through the original aggregation/DISTINCT;
            # split labels before projecting numeric primary IDs. This avoids
            # collapsing equal numeric IDs from different vertex tables.
            aliases = ['key_' + str(i) for i in range(arity)] + ['value_' + str(i) for i in range(len(values))]
            prefix += 'WITH ' + distinct + ', '.join(item['expression'] + ' AS ' + ident(alias)
                                                    for item, alias in zip(items, aliases)) + '\n'
            prefix += 'WHERE ' + ' AND '.join('label(' + ident('key_' + str(i)) + ') = ' +
                                              "'" + label.replace("'", "''") + "'" for i, label in enumerate(labels)) + '\n'
            keys = [ident('key_' + str(i)) + '.' + ident(primary_keys[label]) for i, label in enumerate(labels)]
            if internal_endpoints:
                keys = [ident('key_' + str(i)) for i in range(arity)]
            values = [ident('value_' + str(i)) for i in range(len(values))]
            distinct = ''  # Already applied while graph keys retained their types.
        ddl = []
        presence = None
        if kind == 'derived_edge':
            target = 'IVF_' + suffix + '_' + '_'.join(labels)
            fields = ['FROM ' + ident(labels[0]) + ' TO ' + ident(labels[1])]
            fields += [ident(name) + ' ' + c['type'] for name, c in zip(columns, candidate['columns'])]
            ddl.append('CREATE REL TABLE IF NOT EXISTS ' + ident(target) + '(\n  ' + ',\n  '.join(fields) + '\n);')
            # Empty FILL columns mean insertion of derived edges, including
            # declared value properties. Named columns would update existing edges.
            fill_columns = []
        else:
            target = labels[0] if kind == 'vertex' else candidate['storage']['relationship_type']
            ddl += ['ALTER TABLE ' + ident(target) + ' ADD IF NOT EXISTS ' + ident(name) + ' ' + c['type'] +
                    (' DEFAULT 0' if presence_proof and i == presence_proof['column'] else '') + ';'
                    for i, (name, c) in enumerate(zip(columns, candidate['columns']))]
            fill_columns = list(columns)
            if not presence_proof:
                presence = 'iv_' + suffix + '_present'
                ddl.append('ALTER TABLE ' + ident(target) + ' ADD IF NOT EXISTS ' + ident(presence) + ' BOOL DEFAULT false;')
                fill_columns.append(presence)
                values.append('true')
        body = prefix + 'RETURN ' + distinct + ', '.join(keys + values)
        fill = 'FILL ' + ident(target) + '(' + ', '.join(ident(c) for c in fill_columns) + ') FROM (\n' + body + '\n);'
        branches.append({'target': target, 'labels': labels, 'ddl': ddl, 'fill': fill,
                         'value_columns': columns, 'presence_column': presence,
                         'presence_count_column': columns[presence_proof['column']] if presence_proof else None,
                         'presence_proof': presence_proof})
        branches[-1]['endpoint_encoding'] = 'typed_internal_graph_keys' if internal_endpoints else 'primary_keys'
        if typed_partition is not None:
            branches[-1]['typed_partition'] = typed_partition
    return branches


def producer_blocks(enumeration):
    result = []
    for q in enumeration['input']['queries']:
        for p in q.get('computation_source_spec', {}).get('catalog_projections', []):
            source, final = final_projection(q['cypher'])
            items = final['items']
            keys = [items[i]['expression'] + '.id' for i in p['key_columns']]
            value = items[p['value_column']]['expression']
            body = source[:final['projection']] + 'RETURN ' + ', '.join(keys + [value])
            result.append({'id': q['id'], 'property': p['property'], 'cypher':
                'ALTER TABLE ' + ident(p['relationship_type']) + ' ADD IF NOT EXISTS ' + ident(p['property']) + ' ' + p['type'] + ';\n' +
                'FILL ' + ident(p['relationship_type']) + '(' + ident(p['property']) + ') FROM (\n' + body + '\n);'})
    return result


def validate(record, base, runner, folder):
    cid = record['id']
    commands = list(base)
    for branch in record['branches']:
        commands.extend(branch['ddl'])
        commands.append(branch['fill'])
    ip, op = folder / (cid + '-input.json'), folder / (cid + '-output.json')
    ip.write_text(json.dumps({'commands': commands, 'queries': [{'id': 'indexes', 'cypher': 'CALL show_indexes() RETURN *'}]}))
    with (folder / (cid + '.log')).open('w') as log:
        try:
            run = subprocess.run([str(runner), str(ip), str(op)], stdout=log, stderr=subprocess.STDOUT, timeout=45)
            code = run.returncode
        except subprocess.TimeoutExpired:
            code = 'timeout'
    if code != 0 or not op.exists():
        output = (folder / (cid + '.log')).read_text(errors='replace')
        errors = [line for line in output.splitlines() if 'Error' in line or 'exception' in line or 'Assertion' in line]
        return {'status': 'rejected_or_failed', 'process_status': code,
                'reason': (errors[-1] if errors else output[-1500:])[:2000]}
    result = json.loads(op.read_text())['queries'][0]
    if not result['ok']:
        return {'status': 'empty_build_passed_metadata_unknown', 'reason': result.get('error')}
    return {'status': 'empty_build_passed', 'registered_indexes': len(result['rows']),
            'metadata_rows': result['rows'], 'metadata_columns': result['columns']}


def document(records, enumeration, selected, producers, args):
    by_id = {r['id']: r for r in records}
    chosen = {cid.removesuffix('-rows') for cid in selected['selected']}
    counts = Counter(r.get('validation', {}).get('status', 'not_run') for r in records)
    logical_count = len({r['candidate'].get('logical_definition_key', r['candidate']['definition_key']) for r in records})
    source_map = defaultdict(set)
    for use in enumeration['uses']:
        owner = use['source'].rsplit('/', 2)[0]
        for cid in use['candidate_ids']:
            source_map[cid].add(owner)
    lines = ['# Index candidates and final selection: FILL statements', '',
        f'This file lists **{len(records)} enumerated physical candidates** and, separately, the **{len(chosen)} candidates** of the latest budgeted selection. The selection budget is **{selected["budget_bytes"]} bytes**.', '',
        '- Enumeration source: `' + args.enumeration + '`.',
        '- Selection source: `' + args.selection + '`.',
        f'- The full candidate catalog keeps {len(records)} physical IDs for {logical_count} logical definitions.', '',
        'Navigation: [selected candidates](#selected-candidates) · [all candidate statements](#all-candidates) · [prerequisite computation sources](#producer-fills).', '',
        '## Reading and execution conventions', '',
        '1. The latest selection uses the `-rows` row-table/reference-edge backend. This file maps them back to the original enumeration IDs and exports the native FILL property/derived edge form of the logical computation. The FILL form does not inherit the space or performance conclusions of the row tables, and it is not a verbatim build script of that backend.',
        '2. Each block has the prerequisite ALTER/CREATE and the full FILL. Vertex fills return the primary key and the values; existing edge property fills return both endpoint primary keys and the values; derived edges use a separate table name and `FILL <table>()`, returning the endpoint primary keys and all edge properties, so they are not mistaken for updates of existing edges.',
        '3. `iv_<candidate ID>_vN` holds `value_N` of the candidate. A COUNT that is provably strictly positive in a keyed group uses a count column with default 0 and value > 0 for group presence; other vertices/existing edges add a `iv_<candidate ID>_present` column with default false, set to true for groups in the source result. Reads follow the presence_proof of each branch; actual NULL writes still need equivalence validation on real data.',
        '4. Multi-type graph keys are split into one FILL per concrete label. With value columns, the identity of the graph key across all projections and the required MATCH sources are proven first, then the vertex table type of the original MATCH is restricted; primary keys are projected only inside each single-table branch, keeping the original aggregation/DISTINCT. Derived edges without values keep the graph key and branch by label. Equal numeric IDs in different vertex tables are not merged; original query parameters, aggregation and DISTINCT are kept.',
        '5. Each build block is written for a new target or a first fill. Repeating FILL on a derived edge may insert duplicates; refilling properties first needs the old presence/values cleaned separately. This file has no DROP and no general update/rebuild procedure.',
        '6. All candidates form an alternatives catalog, not a budget plan to deploy in full; the selected items are repeated in section 2 and remain in the full catalog after it.',
        '7. Validation only creates an isomorphic schema in a throw-away empty database and runs the builds; success shows that this binary accepts the builds on empty data, not the values on SF1 data, automatic query rewriting, incremental maintenance, run time or budget fit. The FILL statements of this file were not run on a production database.', '',
        'Validation summary: `' + json.dumps(dict(counts), ensure_ascii=False) + '`. The status and failure reason of each item are in its candidate entry; a successful build on the empty database with 0 registered indexes does not show that automatic rewriting works.', '',
        '## 1. Full candidate index table', '',
        '| Candidate ID | Kind | Original storage | FILL branches | Selected | Validation |', '|---|---|---|---:|---|---|']
    for r in records:
        c = r['candidate']; status = r.get('validation', {}).get('status', 'not_run')
        lines.append(f'| [{r["id"]}](#candidate-{r["id"].lower()}) | {KINDS[c["kind"]]} | {c["storage"]["kind"]} | {len(r["branches"])} | {"yes" if r["id"] in chosen else ""} | {status} |')
    lines += ['', '<a id="selected-candidates"></a>', '', '## 2. Selected candidates', '',
              'Listed in the `build_order` of the selection file. Native FILL changes the physical implementation, so later reads should use the target tables/properties of this file; existing `IVR_ROW_*` rewrites are not converted automatically.', '']

    def entry(r, selected_id=None, anchor=False):
        c = r['candidate']; out = []
        if anchor:
            out += ['<a id="candidate-' + r['id'].lower() + '"></a>', '']
        out += ['### ' + (selected_id or r['id']), '',
                f'Original enumeration ID: `{r["id"]}`; kind: `{KINDS[c["kind"]]}`; keys: `{", ".join(c["keys"])}`; original storage: `{c["storage"]["kind"]}`.', '',
                'Linked queries: ' + ', '.join('`' + q + '`' for q in sorted(source_map[r['id']])) + '.', '']
        v = r.get('validation', {'status': 'not_run'})
        out += ['Validation: `' + v['status'] + '`' + (f'; {v["registered_indexes"]} extended indexes registered in the empty database.' if 'registered_indexes' in v else '.'), '']
        if v.get('reason'):
            out += ['Failure/limitation details:', '', '```text', v['reason'], '```', '']
        ts = tokens(c['source_query'])
        props = {decode(t['text']) for i, t in enumerate(ts) if i and ts[i-1]['text'] == '.'}
        needed = [p for p in producers if p['property'] in props]
        if needed:
            out += ['The computation source properties must be filled correctly before building: ' + ', '.join('`' + p['property'] + '`' for p in needed) + '; see section 4. Declaring the column types alone does not mean the source values exist.', '']
        for branch in r['branches']:
            out += ['Target: `' + branch['target'] + '`; graph key types: `' + ' → '.join(branch['labels']) + '`.', '',
                    '```cypher', '\n'.join(branch['ddl'] + [branch['fill']]), '```', '']
        return out

    for cid in selected['build_order']:
        lines += entry(by_id[cid.removesuffix('-rows')], selected_id=cid)
    lines += ['<a id="all-candidates"></a>', '', '## 3. FILL statements of all enumerated candidates', '']
    for r in records:
        lines += entry(r, anchor=True)
    lines += ['<a id="producer-fills"></a>', '', '## 4. Prerequisite FILL of computation sources', '',
              f'The source computations needed by candidates that read the KNOWS weight property; they are not counted among the {len(records)} candidates. They keep the parameters and logic of the original computation sources; the per-candidate empty-database validation only declares their column types and did not validate their build or incremental maintenance on real data.', '']
    for p in producers:
        lines += ['### ' + p['id'], '', '```cypher', p['cypher'], '```', '']
    lines += ['## 5. Reproduction', '', '```bash',
              'python3 myscripts/export_index_fill_document.py \\',
              '  --enumeration ' + args.enumeration + ' \\',
              '  --selection ' + args.selection + ' \\',
              '  --output ' + args.output + ' \\',
              '  --artifacts ' + args.artifacts + ' \\',
              '  --validate-runner build/tests/unittest/index_rewrite_fixture_runner', '```', '']
    return '\n'.join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--enumeration', required=True)
    parser.add_argument('--selection', required=True)
    parser.add_argument('--output', required=True)
    parser.add_argument('--artifacts', required=True)
    parser.add_argument('--validate-runner')
    args = parser.parse_args()
    enumeration = json.loads(Path(args.enumeration).read_text())
    validate_candidate_parameter_independence(enumeration)
    selected = json.loads(Path(args.selection).read_text())
    schema = yaml.safe_load(Path(enumeration['input']['schema']).read_text())
    primary = {n['type_name']: n['primary_keys'][0] for n in schema['schema']['vertex_types'] if len(n['primary_keys']) == 1}
    candidates = sorted(enumeration['candidates'], key=lambda c: c['id'])
    chosen = {cid.removesuffix('-rows') for cid in selected['selected']}
    if not chosen <= {c['id'] for c in candidates}:
        raise ValueError('Selected physical ID cannot be mapped to the supplied enumeration')
    records = [{'id': c['id'], 'candidate': c, 'branches': render_candidate(c, primary)} for c in candidates]
    producers = producer_blocks(enumeration)
    folder = Path(args.artifacts); folder.mkdir(parents=True, exist_ok=True)
    output = Path(args.output); output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(document(records, enumeration, selected, producers, args))
    if args.validate_runner:
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        base = schema_commands(schema, catalog_properties(enumeration))
        runner = Path(args.validate_runner).resolve()
        for i, record in enumerate(records):
            record['validation'] = validate(record, base, runner, folder)
            if i % 25 == 0 or i == len(records)-1:
                print('Validated', i+1, '/', len(records), flush=True)
    manifest = {'enumeration': args.enumeration, 'selection': args.selection,
                'enumeration_sha256': hashlib.sha256(Path(args.enumeration).read_bytes()).hexdigest(),
                'selection_sha256': hashlib.sha256(Path(args.selection).read_bytes()).hexdigest(),
                'candidate_count': len(records), 'selected_original_ids': sorted(chosen),
                'fill_statement_count': sum(len(r['branches']) for r in records), 'candidates': records}
    (folder / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + '\n')
    output.write_text(document(records, enumeration, selected, producers, args))
    print(output, len(records), 'candidates', manifest['fill_statement_count'], 'FILL statements', flush=True)


if __name__ == '__main__':
    main()
