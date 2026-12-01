"""Generated plans must not introduce observable or unnecessary graph reads."""
import copy
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from myscripts.index_native_materialization import native_realizations
from myscripts.rewrite_index_query import (anonymous_unused_relationships, render_query,
    render_query_variants, query_stages, zero_weight_presence_reads)


ROOT = Path(__file__).resolve().parents[2]
RUNNER = Path(os.environ.get('NEUG_INDEX_FIXTURE_RUNNER',
    str(ROOT / 'build/tests/unittest/index_rewrite_fixture_runner')))


def count_fixture(grouped=False):
    count = dict(kind=5, binding='', name='COUNT', cypher='COUNT(*)',
                 type='INT64', children=[], distinct=False)
    group = dict(kind=2, binding='p', name='id', cypher='p.id', type='INT64', children=[])
    candidate = dict(id='C', definition_key='C', kind=1, keys=['p'],
        nodes=[dict(binding='p', labels=['P']), dict(binding='m', labels=['M'])],
        columns=[dict(kind=1, structural_key='rows', type='INT64')],
        storage=dict(kind='vertex'),
        validation=dict(semantic_proof='rule_checked_under_declared_contracts', source_binding='passed'),
        source_query='MATCH (p:P)-[:R]->(m:M) RETURN p AS key_0, COUNT(*) AS value_0')
    use = dict(scope='local', source='q/0/0', definitions=['C'], candidate_ids=['C'],
        aliases={}, singleton_empty_input=True, distinct=False,
        group_by=[group] if grouped else [], outputs=[group, count] if grouped else [count],
        reads=[dict(bindings=dict(p='p', m='m', r='r'), covered_relationships=[0],
                    columns=dict(rows=0), clause=0, optional=False)],
        remaining_relationships=[], remaining_filters=[],
        recoveries=[dict(rule='R2a', aggregate=count, reads=[0], required_columns=['rows'])],
        query_part=dict(input_bindings=[], aggregates=[count], nodes=candidate['nodes'],
            relationships=[dict(binding='r', source=0, destination=1, types=['R'], directed=True, recursive=False)],
            clauses=[dict(nodes=[0, 1], relationships=[0], optional=False, predicates=[])]))
    native, accesses, builds, rejected = native_realizations(
        dict(candidates=[candidate], uses=[use]), dict(P='id', M='id'))
    assert not rejected, rejected
    query = 'MATCH (p:P)-[:R]->(m:M) RETURN ' + ('p.id AS id, ' if grouped else '') + 'COUNT(*) AS n'
    if grouped:
        query += ' ORDER BY id'
    return query, native['uses'], accesses, {c['id']: c for c in native['candidates']}, builds


def product_count_fixture(factors=2, repeated=True):
    """A chain whose endpoint counts use independent original edge regions."""
    _, one, _, candidates, _ = count_fixture()
    template = copy.deepcopy(next(iter(candidates.values())))
    template.update(id='C', definition_key='C')
    template['storage'] = {'kind': 'vertex'}
    definitions = [template]
    if not repeated:
        other = copy.deepcopy(template)
        other.update(id='D', definition_key='D',
                     source_query=template['source_query'].replace(':R]', ':T]'))
        definitions.append(other)
    count = copy.deepcopy(one[0]['recoveries'][0]['aggregate'])
    nodes, relationships, clauses, reads, query = [], [], [], [], []
    for i in range(factors):
        p, m, r = f'p{i}', f'm{i}', f'r{i}'
        relation = 'T' if not repeated and i else 'R'
        nodes.extend([dict(binding=p, labels=['P']), dict(binding=m, labels=['M'])])
        edge = len(relationships)
        relationships.append(dict(binding=r, source=2*i, destination=2*i+1,
                                  types=[relation], directed=True, recursive=False))
        reads.append(dict(bindings={p: 'p', m: 'm', r: 'r'}, covered_relationships=[edge],
                          columns=dict(rows=0), clause=len(clauses), optional=False))
        clauses.append(dict(nodes=[2*i, 2*i+1], relationships=[edge], optional=False, predicates=[]))
        query.append(f'MATCH ({p}:P)-[:{relation}]->({m}:M)')
        if i + 1 < factors:
            relationships.append(dict(binding=f's{i}', source=2*i, destination=2*i+2,
                                      types=['S'], directed=True, recursive=False))
            clauses.append(dict(nodes=[2*i, 2*i+2], relationships=[edge+1], optional=False, predicates=[]))
            query.append(f'MATCH ({p})-[:S]->(p{i+1}:P)')
    ids = ['C' if repeated or not i else 'D' for i in range(factors)]
    use = dict(scope='local', source='q/0/0', definitions=ids, candidate_ids=ids,
        aliases={}, singleton_empty_input=True, distinct=False, group_by=[], outputs=[count],
        reads=reads, remaining_relationships=list(range(1, len(relationships), 2)), remaining_filters=[],
        recoveries=[dict(rule='R7', aggregate=count, reads=list(range(factors)), required_columns=['rows'])],
        query_part=dict(input_bindings=[], aggregates=[count], nodes=nodes, relationships=relationships,
                        clauses=clauses))
    native, accesses, builds, rejected = native_realizations(
        dict(candidates=definitions, uses=[use]), dict(P='id', M='id'))
    assert not rejected, rejected
    query.append('RETURN COUNT(*) AS n')
    return '\n'.join(query), native['uses'], accesses, {c['id']: c for c in native['candidates']}, builds


class GeneratedNormalizationTests(unittest.TestCase):
    def test_only_unreferenced_relationship_declarations_become_anonymous(self):
        query = ('MATCH (a)-[unused:R]->(b)-[`also_unused`:S*1..2]->(c), '
                 '(c)-[keep:T]->(a), (c)-[reused:U]->(d), (d)-[reused:U]->(c) '
                 'WHERE keep.x=2 RETURN count(*), [keep], "unused"')
        result, removed = anonymous_unused_relationships(query)
        self.assertEqual(removed, ['unused', 'also_unused'])
        self.assertIn('()-', result.replace('(a)', '()'))
        self.assertIn('-[:R]->', result)
        self.assertIn('-[:S*1..2]->', result)
        self.assertIn('[keep:T]', result)
        self.assertEqual(result.count('[reused:U]'), 2)
        self.assertIn('[keep], "unused"', result)

    def test_identity_and_projected_edges_keep_names(self):
        for query in ('MATCH (a)-[r:R]->(b)-[s:R]->(c) WHERE r<>s RETURN count(*)',
                      'MATCH (a)-[r:R]->(b) RETURN r',
                      'MATCH (a)-[r:R]->(b) RETURN count(r)',
                      'MATCH (a)-[r:R]->(b) WITH r RETURN r.x'):
            self.assertEqual(anonymous_unused_relationships(query), (query, []))

    def test_wildcard_projection_observes_relationships_without_explicit_names(self):
        for suffix in ('RETURN *', 'WITH DISTINCT * RETURN count(*)',
                       'WITH *, count(*) AS n RETURN n', 'RETURN 1 AS one, *'):
            query = 'MATCH (a)-[r:R]->(b) ' + suffix
            self.assertEqual(anonymous_unused_relationships(query), (query, []))
        query = 'MATCH (a)-[r:R]->(b) RETURN count(*)'
        self.assertEqual(anonymous_unused_relationships(query)[1], ['r'])

    def test_global_count_drops_only_its_zero_weight_presence_test(self):
        query, uses, accesses, candidates, _ = count_fixture()
        rendered = render_query(query, uses, accesses, candidates)
        self.assertEqual(rendered['status'], 'rewritten', rendered)
        self.assertIn('SUM(', rendered['cypher'])
        self.assertIn('THEN 0 ELSE', rendered['cypher'])
        self.assertNotIn(' <> 0', rendered['cypher'])
        grouped, uses, accesses, candidates, _ = count_fixture(True)
        rendered = render_query(grouped, uses, accesses, candidates)
        self.assertEqual(rendered['status'], 'rewritten', rendered)
        self.assertIn(' <> 0', rendered['cypher'])

    def test_count_presence_subsets_preserve_repeated_and_distinct_physical_reads(self):
        for repeated in (False, True):
            with self.subTest(repeated=repeated):
                query, uses, accesses, candidates, _ = product_count_fixture(repeated=repeated)
                variants = render_query_variants(query, uses, accesses, candidates)
                self.assertEqual(len(variants), 4)
                self.assertEqual([v['cypher'].count(' <> 0') for v in variants], [0, 1, 1, 2])
                self.assertEqual(len({v['cypher'] for v in variants}), 4)
                for mask, row in enumerate(variants):
                    self.assertEqual(row['status'], 'rewritten', row)
                    self.assertEqual(row['requires'], sorted(candidates))
                    self.assertEqual(row['read_use_count'], 2)
                    self.assertIn('THEN 0 ELSE SUM(', row['cypher'])
                    proof = row['evidence']['zero_weight_presence_variant']
                    self.assertEqual(proof['subset_mask'], mask)
                    self.assertEqual([r['read_index'] for r in proof['retained_reads']],
                                     [i for i in range(2) if mask & (1 << i)])
                    self.assertNotEqual(proof['eligible_reads'][0]['bindings'], proof['eligible_reads'][1]['bindings'])

    def test_three_count_factors_keep_all_nonzero_filters(self):
        query, uses, accesses, candidates, _ = product_count_fixture(factors=3)
        self.assertEqual(zero_weight_presence_reads(uses[0], query_stages(query)[0], candidates, accesses), set())
        variants = render_query_variants(query, uses, accesses, candidates)
        self.assertEqual(len(variants), 1)
        self.assertEqual(variants[0]['status'], 'rewritten', variants)
        self.assertEqual(variants[0]['cypher'].count(' <> 0'), 3)
        self.assertNotIn(' > 0', variants[0]['cypher'])
        rejected = render_query(query, uses, accesses, candidates,
                                retain_zero_weight_presence=[('q/0/0', 0)])
        self.assertEqual(rejected['status'], 'unsupported')

    def test_zero_weight_gate_rejects_other_consumers_and_presence_contracts(self):
        query, uses, accesses, candidates, _ = count_fixture()
        use = uses[0]
        stage = query_stages(query)[0]
        self.assertEqual(zero_weight_presence_reads(use, stage, candidates, accesses), {0})
        mutations = [lambda u: u.update(distinct=True),
                     lambda u: u['query_part']['clauses'][0].update(optional=True),
                     lambda u: u['query_part'].update(input_bindings=['outer']),
                     lambda u: u['outputs'][0].update(cypher='COUNT(*)+1'),
                     lambda u: u['recoveries'][0].update(rule='R3a')]
        for change in mutations:
            modified = copy.deepcopy(use)
            change(modified)
            self.assertEqual(zero_weight_presence_reads(modified, stage, candidates, accesses), set())
        for tail in ('LIMIT 1', 'ORDER BY n'):
            self.assertEqual(zero_weight_presence_reads(use, dict(stage, projection_tail=tail), candidates, accesses), set())
        modified_accesses = copy.deepcopy(accesses)
        modified_accesses[use['candidate_ids'][0]]['presence_proof']['default'] = -1
        self.assertEqual(zero_weight_presence_reads(use, stage, candidates, modified_accesses), set())

    @unittest.skipUnless(RUNNER.is_file(), 'Build index_rewrite_fixture_runner')
    def test_global_and_grouped_count_keep_parallel_bags_absent_groups_and_empty_zero(self):
        query, uses, accesses, candidates, builds = count_fixture()
        generated = render_query(query, uses, accesses, candidates)['cypher']
        grouped, uses, accesses, candidates, _ = count_fixture(True)
        generated_grouped = render_query(grouped, uses, accesses, candidates)['cypher']
        for empty in (False, True):
            with self.subTest(empty=empty), tempfile.TemporaryDirectory() as directory:
                commands = ['CREATE NODE TABLE P(id INT64, PRIMARY KEY(id))',
                    'CREATE NODE TABLE M(id INT64, PRIMARY KEY(id))',
                    'CREATE REL TABLE R(FROM P TO M)',
                    'CREATE (:P{id:1}),(:P{id:2}),(:P{id:3}),(:M{id:1})']
                if not empty:
                    for pid in (1, 1, 3):
                        commands.append(f'MATCH (p:P),(m:M) WHERE p.id={pid} CREATE (p)-[:R]->(m)')
                commands += next(iter(builds.values()))['commands']
                queries = [dict(id=name, cypher=text) for name, text in
                           [('base', query), ('generated', generated), ('grouped', grouped),
                            ('generated-grouped', generated_grouped)]]
                ip, op = Path(directory) / 'in.json', Path(directory) / 'out.json'
                ip.write_text(json.dumps(dict(commands=commands, queries=queries)))
                process = subprocess.run([str(RUNNER), str(ip), str(op)], capture_output=True,
                    text=True, timeout=60, env={**os.environ, 'NEUG_DISABLE_INDEX_REWRITE': '1'})
                self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
                rows = json.loads(op.read_text())['queries']
                self.assertTrue(all(r['ok'] for r in rows), rows)
                self.assertEqual(rows[0]['rows'], [[0 if empty else 3]])
                self.assertEqual(rows[1]['rows'], rows[0]['rows'])
                self.assertEqual(rows[2]['rows'], [] if empty else [[1, 2], [3, 1]])
                self.assertEqual(rows[3]['rows'], rows[2]['rows'])

    @unittest.skipUnless(RUNNER.is_file(), 'Build index_rewrite_fixture_runner')
    def test_all_filter_subsets_keep_residual_bags_and_zero_or_empty_inputs(self):
        query, uses, accesses, candidates, builds = product_count_fixture()
        variants = render_query_variants(query, uses, accesses, candidates)
        for empty_counts, empty_residual in ((False, False), (True, False), (False, True)):
            with self.subTest(empty_counts=empty_counts, empty_residual=empty_residual), tempfile.TemporaryDirectory() as directory:
                commands = ['CREATE NODE TABLE P(id INT64, PRIMARY KEY(id))',
                    'CREATE NODE TABLE M(id INT64, PRIMARY KEY(id))',
                    'CREATE REL TABLE R(FROM P TO M)', 'CREATE REL TABLE S(FROM P TO P)',
                    'CREATE (:P{id:1}),(:P{id:2}),(:P{id:3}),(:M{id:1})']
                if not empty_counts:
                    for pid in (1, 1, 3):
                        commands.append(f'MATCH (p:P),(m:M) WHERE p.id={pid} CREATE (p)-[:R]->(m)')
                if not empty_residual:
                    # Parallel residual edges, a self-loop, and both zero-factor sides.
                    for left, right in ((1, 3), (1, 3), (1, 1), (1, 2), (2, 3)):
                        commands.append(f'MATCH (p:P),(q:P) WHERE p.id={left} AND q.id={right} CREATE (p)-[:S]->(q)')
                commands += next(iter(builds.values()))['commands']
                queries = [dict(id='base', cypher=query)] + [dict(id=str(i), cypher=v['cypher']) for i, v in enumerate(variants)]
                ip, op = Path(directory) / 'in.json', Path(directory) / 'out.json'
                ip.write_text(json.dumps(dict(commands=commands, queries=queries)))
                process = subprocess.run([str(RUNNER), str(ip), str(op)], capture_output=True,
                    text=True, timeout=60, env={**os.environ, 'NEUG_DISABLE_INDEX_REWRITE': '1'})
                self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
                rows = json.loads(op.read_text())['queries']
                self.assertTrue(all(r['ok'] for r in rows), rows)
                expected = [[0 if empty_counts or empty_residual else 8]]
                self.assertTrue(all(row['rows'] == expected for row in rows), rows)


if __name__ == '__main__':
    unittest.main()
