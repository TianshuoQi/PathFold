"""Execute exact selected Q3 bag/COUNT witnesses against a finite oracle.

This development validation is separate from candidate generation and pricing.
The source and FILL texts are archived inputs; implicit rewriting is disabled.
"""
import argparse
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import subprocess

import yaml

from .count_graph_semantics import _schema_primary_keys
from .lsqb_count_semantics import validate


EDGES = [('Person_knows_Person', 'Person', 'Person'),
         ('Person_isLocatedIn_City', 'Person', 'City'),
         ('City_isPartOf_Country', 'City', 'Country')]


def read(path):
    return json.loads(Path(path).read_text())


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + '\n')


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def oracle(nodes, edges):
    knows, location, country = Counter(), Counter(), Counter()
    for left, right in edges['Person_knows_Person']:
        # NeuG BOTH expansion visits both orientations, including a self-loop.
        # Variables are homomorphic: a, b and c may hold the same Person.
        knows[left, right] += 1
        knows[right, left] += 1
    for person, city in edges['Person_isLocatedIn_City']:
        location[person, city] += 1
    for city, target in edges['City_isPartOf_Country']:
        country[city, target] += 1
    counts = {(person, target): sum(location[person, city] * country[city, target]
              for city in nodes['City']) for person in nodes['Person'] for target in nodes['Country']}
    return sum(knows[a, b] * knows[b, c] * knows[c, a] * counts[a, t] * counts[b, t] * counts[c, t]
               for a in nodes['Person'] for b in nodes['Person'] for c in nodes['Person']
               for t in nodes['Country'])


def setup(nodes, edges):
    result = [f'CREATE NODE TABLE {label}({label}Id INT64 PRIMARY KEY)' for label in nodes]
    result += [f'CREATE REL TABLE {name}(FROM {source} TO {target})' for name, source, target in EDGES]
    result += ['CREATE ' + ','.join(f'(:{label} {{{label}Id:{value}}})' for value in values)
               for label, values in nodes.items() if values]
    for name, source, target in EDGES:
        result += [f'MATCH (a:{source} {{{source}Id:{left}}}), (b:{target} {{{target}Id:{right}}}) '
                   f'CREATE (a)-[:{name}]->(b)' for left, right in edges[name]]
    return result


def run(root):
    root = Path(root).resolve()
    source = Path(read(root / 'manifest.json')['source'])
    output = root / 'validation/selected-generated-plans/q3-fixtures'
    if output.exists():
        raise ValueError('Preserve previous validation artifacts; choose a fresh root')
    output.mkdir(parents=True)
    prepared = read(source / 'plans/prepared.json')
    plans = {p['id']: p for p in prepared['pending_plans']}
    jobs = {j['id']: j for j in prepared['jobs']}
    builds = read(source / 'plans/native-builds.json')
    enumeration = read(source / 'plans/native-enumeration.json')
    original = next(q['cypher'] for q in enumeration['input']['queries'] if q['id'] == 'q3')
    proof_root = root / 'validation/selected-generated-plans'
    selected_rows = [r for r in read(proof_root / 'summary.json')['rows'] if r['query_id'] == 'q3']
    selected = {r['plan_id']: plans[r['plan_id']] for r in selected_rows}
    if not selected:
        raise ValueError('No selected Q3 witnesses')
    for row in selected_rows:
        if (row['status'] != 'bound_semantics_proved' or
                sha(proof_root / row['proof']) != row['proof_sha256']):
            raise ValueError('Q3 witness needs its current exact bound proof: ' + row['plan_id'])
    candidates = sorted({cid for plan in selected.values() for cid in plan['requires']})
    definitions = {c['id']: c for c in enumeration['candidates']}
    schema = yaml.safe_load((source / 'prepare/schema.yaml').read_text())
    keys = _schema_primary_keys(enumeration)
    carrier_proofs = {}
    for cid in candidates:
        checked = validate(definitions[cid], builds[cid], keys, schema)
        # The complete actual FILL parser distinguishes bag rows from grouped
        # COUNT values. Neither needs a source relationship FD. Presence/scalar
        # paths are deliberately outside this broader-bag fixture gate.
        if (checked['storage_kind'] not in ('bag_edge', 'derived_edge') or
                len(checked['keys']) != 2 or
                any(label not in {'Person', 'City', 'Country'}
                    for labels in checked['nodes'].values() for label in labels) or
                any(typ not in {name for name, _, _ in EDGES}
                    for edge in checked['edges'] for typ in edge['types'])):
            raise ValueError('Review this new Q3 carrier shape before broader-bag validation: ' + cid)
        carrier_proofs[cid] = checked
    save(output / 'carrier-definitions.json', carrier_proofs)
    queries = [dict(id='original:q3', cypher=original)]
    queries += [dict(id=pid, cypher=jobs[p['evidence']['components'][0]['job_id']]['cypher'])
                for pid, p in sorted(selected.items())]
    nodes = dict(Person=[1, 2, 3, 4], City=[10, 11, 12, 13], Country=[100, 101])
    wider = dict(Person_knows_Person=[[1, 2], [1, 2], [2, 1], [2, 3], [3, 1], [1, 4], [4, 3]],
                 Person_isLocatedIn_City=[[1, 10], [1, 10], [1, 11], [2, 11], [2, 12], [3, 10], [3, 12], [4, 13]],
                 City_isPartOf_Country=[[10, 100], [10, 100], [11, 100], [11, 101], [12, 101], [13, 101]])
    scoped = dict(Person_knows_Person=wider['Person_knows_Person'],
                  Person_isLocatedIn_City=[[1, 10], [2, 11], [3, 10], [4, 13]],
                  City_isPartOf_Country=[[10, 100], [11, 100], [12, 101], [13, 101]])
    mapping = {label: {value: index for index, value in enumerate(values)} for label, values in nodes.items()}
    collision_nodes = {label: list(values.values()) for label, values in mapping.items()}
    collision_edges = {name: [[mapping[source][left], mapping[target][right]] for left, right in wider[name]]
                       for name, source, target in EDGES}
    if oracle(collision_nodes, collision_edges) != oracle(nodes, wider):
        raise ValueError('Independent typed ID renaming changed oracle result')
    coincident = dict(wider, Person_knows_Person=wider['Person_knows_Person'] + [[1, 1]])
    fixtures = [('contract-bags', nodes, scoped), ('broader-bags', nodes, wider),
                ('typed-id-collisions', collision_nodes, collision_edges),
                ('runtime-equal-persons', nodes, coincident),
                ('empty-edges', nodes, {name: [] for name, _, _ in EDGES}),
                ('empty-vertices', {label: [] for label in nodes}, {name: [] for name, _, _ in EDGES})]
    engine = (root / 'engine').resolve()
    runner = engine / 'validation-binaries/index_rewrite_fixture_runner'
    env = {**os.environ, 'LD_LIBRARY_PATH': str(engine), 'NEUG_DISABLE_INDEX_REWRITE': '1'}
    env.pop('NEUG_INDEX_REWRITE_ALLOW_TARGETS', None)
    rows = []
    for mode, fixture_nodes, edges in fixtures:
        folder = output / mode
        commands = setup(fixture_nodes, edges) + [command for cid in candidates for command in builds[cid]['commands']]
        expected = [[oracle(fixture_nodes, edges)]]
        save(folder / 'input.json', dict(commands=commands, queries=queries))
        save(folder / 'oracle.json', dict(nodes=fixture_nodes, edge_bags=edges, expected=expected))
        with (folder / 'runner.log').open('w') as log:
            process = subprocess.run([str(runner), str(folder / 'input.json'), str(folder / 'output.json')],
                                     env=env, stdout=log, stderr=subprocess.STDOUT, timeout=180)
        raw = read(folder / 'output.json') if (folder / 'output.json').exists() else {}
        actual = {q['id']: q for q in raw.get('queries', [])}
        results = []
        for query in queries:
            observed = actual.get(query['id'], {})
            passed = observed.get('ok') and observed.get('rows') == expected and observed.get('columns') == ['count'] \
                and observed.get('types') == ['int64_array']
            results.append(dict(id=query['id'], passed=bool(passed), expected=expected,
                                observed=observed.get('rows'), error=observed.get('error')))
        rows.append(dict(mode=mode, returncode=process.returncode,
                         passed=process.returncode == 0 and len(actual) == len(queries)
                         and all(r['passed'] for r in results), queries=results,
                         evidence_sha256={name: sha(folder / name) for name in ('input.json', 'output.json', 'oracle.json')
                                          if (folder / name).exists()}))
    files = [Path(__file__), Path(__file__).with_name('lsqb_count_semantics.py'),
             Path(__file__).with_name('count_graph_semantics.py'),
             source / 'prepare/schema.yaml', output / 'carrier-definitions.json',
             source / 'plans/native-builds.json', source / 'plans/prepared.json',
             source / 'plans/native-enumeration.json', root / 'validation/selected-generated-plans/summary.json',
             root / 'manifest.json', runner, engine / 'libneug.so']
    summary = dict(status='passed' if all(r['passed'] for r in rows) else 'failed',
                   generated_plan_count=len(selected), query_cases=len(queries) * len(fixtures),
                   actual_relationship_FD_dependencies=[], implicit_rewriting=False,
                   scope='independent finite fixtures of exact selected Q3 bag/COUNT witnesses; not a universal physical proof',
                   rows=rows, evidence_sha256={str(p): sha(p) for p in files})
    save(output / 'summary.json', summary)
    print(json.dumps({k: v for k, v in summary.items() if k not in ('rows', 'evidence_sha256')}))
    if summary['status'] != 'passed':
        raise ValueError('Selected Q3 witness differs from independent finite oracle')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True)
    run(parser.parse_args(argv).root)


if __name__ == '__main__':
    main()
