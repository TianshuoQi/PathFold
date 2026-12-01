"""Sequential COUNT rewrites operate on complete executable intermediate queries.

The compiler probe only registers metadata. The fixture runner accepts no
database path and creates a disposable tiny graph. No Hetionet data is opened.
Every invocation starts a fresh process: the second rewrite must follow from
the submitted query and public catalog, never private state from the first.
"""
import copy
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import yaml

from myscripts.index_runtime_batches import runner_environment


ROOT = Path(__file__).resolve().parents[2]
RUNNER = Path(os.environ.get('NEUG_INDEX_FIXTURE_RUNNER',
    os.environ.get('NEUG_INDEX_REWRITE_FIXTURE_RUNNER',
                   ROOT / 'build/tests/unittest/index_rewrite_fixture_runner')))
PROBE = Path(os.environ.get('PATHFOLD_METADATA_PROBE', ROOT / 'build/examples/cpp/check_index_rewrites'))
BENCHMARK = Path(os.environ.get('NEUG_INDEX_BENCHMARK_RUNNER',
                               ROOT / 'build/examples/cpp/benchmark_index_queries'))
PATTERN = 'MATCH (left:Left)-[:R]->(anchor:Anchor)-[:S]->(right:Right) '


def fixture(names=('a_count', 'b_count')):
    vertices = []
    for index, label in enumerate(('Left', 'Anchor', 'Right')):
        properties = ['id', 'value'] + (list(names) if label == 'Anchor' else [])
        vertices.append({'type_id': index, 'type_name': label, 'primary_keys': ['id'],
            'properties': [{'property_id': i, 'property_name': name,
                'property_type': {'primitive_type': 'DT_SIGNED_INT64'}}
                for i, name in enumerate(properties)]})
    edges = [{'type_id': i, 'type_name': name, 'properties': [],
        'vertex_type_pair_relations': [{'source_vertex': source, 'destination_vertex': target,
                                      'relation': 'MANY_TO_MANY'}]}
        for i, (name, source, target) in enumerate((('R', 'Left', 'Anchor'), ('S', 'Anchor', 'Right')))]
    sources = ['MATCH (left:Left)-[:R]->(anchor:Anchor) RETURN anchor.id, COUNT(*)',
               'MATCH (anchor:Anchor)-[:S]->(right:Right) RETURN anchor.id, COUNT(*)']
    candidates = [{'id': identity, 'fills': ['FILL Anchor(' + name + ') FROM (' + source + ')'],
        'properties': [{'table': 'Anchor', 'property': name}]}
        for identity, name, source in zip(('A', 'B'), names, sources)]
    return {'schema': {'vertex_types': vertices, 'edge_types': edges}}, candidates


def intermediate(which, names=('a_count', 'b_count'), *, grouped=False, predicate=None):
    """The full executable query after exactly one source region is counted."""
    name = names[0 if which == 'A' else 1]
    pattern = ('MATCH (anchor:Anchor)-[:S]->(right:Right) ' if which == 'A'
               else 'MATCH (left:Left)-[:R]->(anchor:Anchor) ')
    expression = 'SUM(anchor.' + name + ')'
    prefix = pattern + 'WHERE anchor.' + name + ' > 0 '
    if predicate:
        prefix += 'AND (' + predicate + ') '
    if grouped:
        return prefix + 'RETURN anchor.id AS id, ' + expression + ' AS n ORDER BY id'
    # Preserve the complete first COUNT query's global-zero contract.
    return prefix + 'RETURN CASE WHEN ' + expression + ' IS NULL THEN 0 ELSE ' + expression + ' END AS n'


def original(*, grouped=False, predicate=None):
    prefix = PATTERN + ('WHERE ' + predicate + ' ' if predicate else '')
    return prefix + ('RETURN anchor.id AS id, COUNT(*) AS n ORDER BY id' if grouped
                     else 'RETURN COUNT(*) AS n')


def commands(case='bags', names=('a_count', 'b_count')):
    setup = ['CREATE NODE TABLE Left(id INT64,value INT64,PRIMARY KEY(id))',
             'CREATE NODE TABLE Right(id INT64,value INT64,PRIMARY KEY(id))',
             'CREATE NODE TABLE Anchor(id INT64,value INT64,' + names[0] + ' INT64,' + names[1] +
             ' INT64,PRIMARY KEY(id))',
             'CREATE REL TABLE R(FROM Left TO Anchor)', 'CREATE REL TABLE S(FROM Anchor TO Right)']
    if case == 'empty':
        return setup
    setup += ['CREATE (:Left {id:1,value:2}),(:Left {id:2,value:3})',
              'CREATE (:Right {id:1,value:2}),(:Right {id:2,value:5})',
              'CREATE (:Anchor {id:1,value:7}),(:Anchor {id:2,value:2}),'
              '(:Anchor {id:3,value:3}),(:Anchor {id:4,value:4}),(:Anchor {id:5,value:-3})']
    # Anchor 1 has 3 x 3 source rows, including parallel physical edges.
    # Anchors 2 and 3 each lack one region. Anchor 4 has 2 x 1, anchor 5 1 x 2.
    left = [(1, 1), (1, 1), (2, 1), (1, 2), (1, 4), (1, 4), (2, 5)]
    right = [(1, 1), (1, 1), (1, 2), (3, 1), (4, 2), (5, 1), (5, 2)]
    if case != 'no-left':
        setup += [f'MATCH (left:Left),(anchor:Anchor) WHERE left.id={a} AND anchor.id={b} '
                  'CREATE (left)-[:R]->(anchor)' for a, b in left]
    if case != 'no-right':
        setup += [f'MATCH (anchor:Anchor),(right:Right) WHERE anchor.id={a} AND right.id={b} '
                  'CREATE (anchor)-[:S]->(right)' for a, b in right]
    return setup


def two_hop_hetionet_fixture():
    """Copy the real I331/I53 source shapes without depending on run artifacts."""
    names = ('iv_331c62ff2802fb75-native_v0', 'iv_53cd97e138233d86-native_v0')
    labels = ('Compound', 'Gene', 'BiologicalProcess', 'Disease')
    relations = [('BINDS_CbG', 'Compound', 'Gene'),
                 ('PARTICIPATES_GpBP', 'Gene', 'BiologicalProcess'),
                 ('ASSOCIATES_DaG', 'Disease', 'Gene')]
    vertices = [{'type_id': i, 'type_name': label, 'primary_keys': ['id'], 'properties': [
        {'property_id': j, 'property_name': name, 'property_type': {'primitive_type': 'DT_SIGNED_INT64'}}
        for j, name in enumerate(['id'] + (list(names) if label == 'BiologicalProcess' else []))]}
        for i, label in enumerate(labels)]
    edges = [{'type_id': i, 'type_name': name, 'properties': [], 'vertex_type_pair_relations': [
        {'source_vertex': source, 'destination_vertex': target, 'relation': 'MANY_TO_MANY'}]}
        for i, (name, source, target) in enumerate(relations)]
    candidates, build_commands = [], []
    for name, relation, target in [(names[0], 'ASSOCIATES_DaG', 'Disease'),
                                    (names[1], 'BINDS_CbG', 'Compound')]:
        fill = (f'FILL `BiologicalProcess`(`{name}`) FROM (\n'
            'MATCH (`n0`:`BiologicalProcess`)-[`e0`:`PARTICIPATES_GpBP`]-(`n1`:`Gene`)\n'
            f'MATCH (`n1`:`Gene`)-[`e1`:`{relation}`]-(`n2`:`{target}`)\n'
            'RETURN `n0`.`id`, COUNT(*)\n);')
        candidates.append({'id': name, 'fills': [fill],
            'properties': [{'table': 'BiologicalProcess', 'property': name}]})
        build_commands += [f'ALTER TABLE `BiologicalProcess` ADD IF NOT EXISTS `{name}` INT64 DEFAULT 0;', fill]
    setup = [f'CREATE NODE TABLE {label}(id INT64,PRIMARY KEY(id))' for label in labels]
    setup += [f'CREATE REL TABLE {name}(FROM {source} TO {target})' for name, source, target in relations]
    setup += ['CREATE (:Compound {id:1}),(:Compound {id:2})',
              'CREATE (:Gene {id:1}),(:Gene {id:2}),(:Gene {id:3}),(:Gene {id:4})',
              'CREATE (:BiologicalProcess {id:1}),(:BiologicalProcess {id:2}),(:BiologicalProcess {id:3})',
              'CREATE (:Disease {id:1}),(:Disease {id:2})']
    pairs = {'BINDS_CbG': [(1, 1), (1, 1), (2, 4)],
             'PARTICIPATES_GpBP': [(1, 1), (1, 1), (1, 1), (2, 1), (2, 1), (3, 2), (4, 3)],
             'ASSOCIATES_DaG': [(1, 2), (1, 2), (2, 3)]}
    for relation, source, target in relations:
        setup += [f'MATCH (a:{source}),(b:{target}) WHERE a.id={left} AND b.id={right} '
                  f'CREATE (a)-[:{relation}]->(b)' for left, right in pairs[relation]]
    query = ('MATCH (c:Compound)-[:BINDS_CbG]-(g1:Gene) '
             'MATCH (g1)-[:PARTICIPATES_GpBP]-(bp:BiologicalProcess) '
             'MATCH (bp)-[:PARTICIPATES_GpBP]-(g2:Gene) '
             'MATCH (g2)-[:ASSOCIATES_DaG]-(d:Disease) RETURN COUNT(*) AS count')
    graphs = ['MATCH (c:Compound)-[:BINDS_CbG]-(g:Gene) '
              'MATCH (g)-[:PARTICIPATES_GpBP]-(anchor:BiologicalProcess)',
              'MATCH (anchor:BiologicalProcess)-[:PARTICIPATES_GpBP]-(g:Gene) '
              'MATCH (g)-[:ASSOCIATES_DaG]-(d:Disease)']
    queries = {'original': query}
    for side, name, graph in zip(('right', 'left'), names, graphs):
        value = f'SUM(anchor.`{name}`)'
        queries['after-' + side] = graph + f' RETURN CASE WHEN {value} IS NULL THEN 0 ELSE {value} END AS count'
    return {'schema': {'vertex_types': vertices, 'edge_types': edges}}, candidates, setup, build_commands, queries, names


class Harness:
    def probe(self, candidates, queries, names=('a_count', 'b_count'), *, declared_schema=None):
        schema = declared_schema or fixture(names)[0]
        with tempfile.TemporaryDirectory(prefix='sequential-count-metadata-') as directory:
            folder = Path(directory)
            (folder / 'schema.yaml').write_text(yaml.safe_dump(schema, sort_keys=False))
            (folder / 'input.json').write_text(json.dumps({'candidates': candidates, 'queries': [
                {'id': name, 'cypher': query} for name, query in queries.items()]}))
            process = subprocess.run([str(PROBE), '--schema', str(folder / 'schema.yaml'),
                '--input', str(folder / 'input.json'), '--output', str(folder / 'output.json'), '--compile-only'],
                capture_output=True, text=True, timeout=60, env=runner_environment(implicit_rewrite=True))
            self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
            report = json.loads((folder / 'output.json').read_text())
            self.assertFalse(report['opens_database'])
            self.assertFalse(report['executes_queries'])
            self.assertFalse(report['executes_fills'])
            rows = {row['id']: row for row in report['queries']}
            for row in rows.values():
                self.assertTrue(row['planned'], row)
                self.assertEqual(row['columns'], row['baseline_columns'], row)
            return rows

    def execute(self, setup, queries, *, implicit):
        with tempfile.TemporaryDirectory(prefix='sequential-count-execution-') as directory:
            folder = Path(directory)
            (folder / 'input.json').write_text(json.dumps({'commands': setup, 'queries': [
                {'id': name, 'cypher': query} for name, query in queries.items()]}))
            process = subprocess.run([str(RUNNER), str(folder / 'input.json'), str(folder / 'output.json')],
                capture_output=True, text=True, timeout=60,
                env=runner_environment(implicit_rewrite=implicit))
            self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
            rows = {row['id']: row for row in json.loads((folder / 'output.json').read_text())['queries']}
            for row in rows.values():
                self.assertTrue(row['ok'], row)
            return rows

    def same_result(self, left, right):
        for field in ('columns', 'types', 'rows'):
            self.assertEqual(left[field], right[field], (field, left, right))

    def reads(self, row):
        return ({read.get('property') for read in row['semantic_reads'] if read['kind'] == 'property'},
                {read['table'] for read in row['semantic_reads'] if read['kind'] == 'relationship'})


@unittest.skipUnless(PROBE.is_file(), 'Build check_index_rewrites')
class SequentialCountMetadataTests(Harness, unittest.TestCase):
    def test_real_two_hop_undirected_fill_sources_and_fresh_intermediates(self):
        schema, candidates, _, _, queries, names = two_hop_hetionet_fixture()
        for name, row in self.probe(candidates, queries, declared_schema=schema).items():
            self.assertTrue(row['automatic_rewrite_success'], (name, row))
            properties, relations = self.reads(row)
            self.assertTrue(set(names).issubset(properties), (name, row))
            self.assertFalse({'BINDS_CbG', 'PARTICIPATES_GpBP', 'ASSOCIATES_DaG'} & relations, (name, row))

    def test_one_index_leaves_a_complete_query_over_exactly_the_other_region(self):
        _, candidates = fixture()
        for which, candidate, absent, present in [('A', candidates[0], 'R', 'S'),
                                                   ('B', candidates[1], 'S', 'R')]:
            with self.subTest(which=which):
                rows = self.probe([candidate], {'original': original(), 'intermediate': intermediate(which)})
                self.assertTrue(rows['original']['automatic_rewrite_success'], rows['original'])
                properties, relations = self.reads(rows['original'])
                self.assertIn(candidate['properties'][0]['property'], properties)
                self.assertNotIn(absent, relations)
                self.assertIn(present, relations)
                self.assertFalse(rows['intermediate']['automatic_rewrite_success'], rows['intermediate'])

    def test_both_name_orders_and_registration_orders_rewrite_only_remaining_region(self):
        for names in [('a_count', 'z_count'), ('z_count', 'a_count')]:
            _, candidates = fixture(names)
            for reverse in (False, True):
                with self.subTest(names=names, reverse=reverse):
                    queries = {'original': original(), 'grouped': original(grouped=True),
                        'retained-predicate': original(predicate='anchor.id=1'),
                        'after-A': intermediate('A', names), 'after-B': intermediate('B', names),
                        'grouped-after-A': intermediate('A', names, grouped=True),
                        'filtered-after-B': intermediate('B', names, predicate='anchor.id=1')}
                    rows = self.probe(list(reversed(candidates)) if reverse else candidates, queries, names)
                    for label, row in rows.items():
                        self.assertTrue(row['automatic_rewrite_success'], (label, row))
                        properties, relations = self.reads(row)
                        self.assertTrue(set(names).issubset(properties), (label, row))
                        self.assertFalse({'R', 'S'} & relations, (label, row))

    def test_nullable_and_all_null_sum_of_public_count_remain_sum(self):
        _, candidates = fixture()
        prefix = 'MATCH (anchor:Anchor)-[:S]->(right:Right) WHERE anchor.a_count>0 '
        expression = "CASE WHEN anchor.id=4 THEN CAST(NULL,'INT64') ELSE anchor.a_count END"
        queries = {'mixed': prefix + 'RETURN SUM(' + expression + ') AS n',
            'all-null': prefix + 'AND anchor.id=4 RETURN SUM(' + expression + ') AS n',
            'grouped': prefix + 'RETURN anchor.id AS id,SUM(' + expression + ') AS n ORDER BY id'}
        for row in self.probe(candidates, queries).values():
            self.assertTrue(row['automatic_rewrite_success'], row)
            properties, relations = self.reads(row)
            self.assertTrue({'a_count', 'b_count'}.issubset(properties), row)
            self.assertNotIn('S', relations, row)

    def test_hidden_operands_cross_filters_distinct_optional_are_rejected(self):
        _, candidates = fixture()
        prefix = 'MATCH (anchor:Anchor)-[:S]->(right:Right) '
        queries = {
            'hidden-sum': prefix + 'RETURN SUM(right.value) AS n',
            'distinct': prefix + 'RETURN SUM(DISTINCT anchor.a_count) AS n',
            'optional': 'MATCH (anchor:Anchor) OPTIONAL MATCH (anchor)-[:S]->(right:Right) '
                        'RETURN SUM(anchor.a_count) AS n',
            'hidden-predicate': prefix + 'WHERE right.value=anchor.a_count RETURN SUM(anchor.a_count) AS n',
            'cross-hidden': PATTERN + 'WHERE left.value=right.value RETURN COUNT(*) AS n'}
        for name, row in self.probe(candidates, queries).items():
            self.assertFalse(row['automatic_rewrite_success'], (name, row))
            self.assertIn('S', self.reads(row)[1], row)
        # A retained INT64 operand needs no separate COUNT origin: the new
        # region's registered row count is its exact multiplicity. This also
        # applies to an independently submitted executable intermediate query.
        for query in (intermediate('A'), prefix + 'RETURN SUM(anchor.a_count) AS n',
                      prefix + 'RETURN SUM(anchor.value) AS n'):
            row = self.probe([candidates[1]], {'only-B': query})['only-B']
            self.assertTrue(row['automatic_rewrite_success'], row)
            self.assertNotIn('S', self.reads(row)[1])
            self.assertIn('b_count', self.reads(row)[0])

    def test_nullable_property_count_and_distinct_count_are_not_row_multiplicity(self):
        _, candidates = fixture()
        for aggregate in ('COUNT(right.value)', 'COUNT(DISTINCT right)'):
            changed = copy.deepcopy(candidates)
            changed[1]['fills'][0] = changed[1]['fills'][0].replace('COUNT(*)', aggregate)
            row = self.probe(changed, {'after-A': intermediate('A')})['after-A']
            self.assertFalse(row['automatic_rewrite_success'], row)
            self.assertIn('S', self.reads(row)[1])

    def test_public_count_operand_on_a_hidden_node_cannot_survive_elimination(self):
        schema, candidates = fixture()
        schema['schema']['vertex_types'][2]['properties'].append({'property_id': 2,
            'property_name': 'other_count', 'property_type': {'primitive_type': 'DT_SIGNED_INT64'}})
        schema['schema']['edge_types'].append({'type_id': 2, 'type_name': 'T', 'properties': [],
            'vertex_type_pair_relations': [{'source_vertex': 'Right', 'destination_vertex': 'Left',
                                           'relation': 'MANY_TO_MANY'}]})
        candidates.append({'id': 'C', 'fills': ['FILL Right(other_count) FROM '
            '(MATCH (right:Right)-[:T]->(left:Left) RETURN right.id,COUNT(*))'],
            'properties': [{'table': 'Right', 'property': 'other_count'}]})
        query = ('MATCH (anchor:Anchor)-[:S]->(right:Right) '
                 'RETURN SUM(right.other_count) AS n')
        row = self.probe(candidates, {'hidden-public-count': query}, declared_schema=schema)['hidden-public-count']
        self.assertFalse(row['automatic_rewrite_success'], row)
        self.assertIn('S', self.reads(row)[1])


@unittest.skipUnless(RUNNER.is_file(), 'Build index_rewrite_fixture_runner')
class SequentialCountExecutionTests(Harness, unittest.TestCase):
    @unittest.skipUnless(PROBE.is_file(), 'Build check_index_rewrites')
    def test_three_independent_regions_continue_from_an_executable_count_product(self):
        schema, candidates = fixture()
        schema['schema']['vertex_types'][1]['properties'].append({'property_id': 4,
            'property_name': 'c_count', 'property_type': {'primitive_type': 'DT_SIGNED_INT64'}})
        schema['schema']['edge_types'].append({'type_id': 2, 'type_name': 'T', 'properties': [],
            'vertex_type_pair_relations': [{'source_vertex': 'Anchor', 'destination_vertex': 'Left',
                                           'relation': 'MANY_TO_MANY'}]})
        candidates.append({'id': 'C', 'fills': ['FILL Anchor(c_count) FROM '
            '(MATCH (anchor:Anchor)-[:T]->(extra:Left) RETURN anchor.id,COUNT(*))'],
            'properties': [{'table': 'Anchor', 'property': 'c_count'}]})
        query = PATTERN + 'MATCH (anchor)-[:T]->(extra:Left) RETURN COUNT(*) AS n'
        product = 'SUM(anchor.a_count * anchor.b_count)'
        after_two = ('MATCH (anchor:Anchor)-[:T]->(extra:Left) '
            'WHERE anchor.a_count>0 AND anchor.b_count>0 RETURN CASE WHEN ' + product +
            ' IS NULL THEN 0 ELSE ' + product + ' END AS n')
        # The already-counted R and S regions do not occur in this fresh request.
        # Only T can match now; recognizing the public count product must recurse.
        setup = commands() + ['ALTER TABLE Anchor ADD c_count INT64',
                              'CREATE REL TABLE T(FROM Anchor TO Left)']
        for anchor, extra in [(1, 1), (1, 1), (2, 1), (3, 2), (4, 1), (4, 1), (4, 2), (5, 2)]:
            setup.append(f'MATCH (anchor:Anchor),(extra:Left) WHERE anchor.id={anchor} AND extra.id={extra} '
                         'CREATE (anchor)-[:T]->(extra)')
        baseline = self.execute(setup, {'original': query}, implicit=False)['original']
        self.assertEqual(baseline['rows'], [[26]])  # 3*3*2 + 2*1*3 + 1*2*1.
        first_two = [fill for candidate in candidates[:2] for fill in candidate['fills']]
        direct = self.execute(setup + first_two, {'after-two': after_two}, implicit=False)['after-two']
        self.same_result(baseline, direct)
        final = self.execute(setup + first_two + candidates[2]['fills'],
                             {'original': query, 'after-two': after_two}, implicit=True)
        for result in final.values():
            self.same_result(baseline, result)
        plans = self.probe(candidates, {'original': query, 'after-two': after_two}, declared_schema=schema)
        for name, plan in plans.items():
            self.assertTrue(plan['automatic_rewrite_success'], (name, plan))
            properties, relations = self.reads(plan)
            self.assertTrue({'a_count', 'b_count', 'c_count'}.issubset(properties), (name, plan))
            self.assertFalse({'R', 'S', 'T'} & relations, (name, plan))

    def test_parallel_edges_missing_regions_and_empty_graph_preserve_every_intermediate(self):
        for case in ('bags', 'no-left', 'no-right', 'empty'):
            with self.subTest(case=case):
                queries = {'global': original(), 'grouped': original(grouped=True),
                           'filtered': original(predicate='anchor.id=1')}
                baseline = self.execute(commands(case), queries, implicit=False)
                self.assertEqual(baseline['global']['rows'], [[13 if case == 'bags' else 0]])
                self.assertEqual(baseline['grouped']['rows'], [[1, 9], [4, 2], [5, 2]] if case == 'bags' else [])
                _, candidates = fixture()
                for which, candidate in zip(('A', 'B'), candidates):
                    mids = {'global': intermediate(which), 'grouped': intermediate(which, grouped=True),
                            'filtered': intermediate(which, predicate='anchor.id=1')}
                    setup = commands(case) + candidate['fills']
                    # The explicit first result executes with rewriting disabled.
                    direct = self.execute(setup, mids, implicit=False)
                    first = self.execute(setup, queries, implicit=True)
                    for name in queries:
                        self.same_result(baseline[name], direct[name])
                        self.same_result(baseline[name], first[name])
                for names, reverse in [(('a_count', 'z_count'), False), (('z_count', 'a_count'), True)]:
                    _, both = fixture(names)
                    if reverse:
                        both.reverse()
                    setup = commands(case, names) + [fill for c in both for fill in c['fills']]
                    full_queries = dict(queries)
                    for which in ('A', 'B'):
                        full_queries['after-' + which] = intermediate(which, names)
                        full_queries['grouped-after-' + which] = intermediate(which, names, grouped=True)
                    full = self.execute(setup, full_queries, implicit=True)
                    for name in queries:
                        self.same_result(baseline[name], full[name])
                    for which in ('A', 'B'):
                        self.same_result(baseline['global'], full['after-' + which])
                        self.same_result(baseline['grouped'], full['grouped-after-' + which])

    def test_nullable_public_count_weight_and_ordinary_signed_sum_keep_types_and_nulls(self):
        _, candidates = fixture()
        first, both = candidates[0]['fills'], [fill for c in candidates for fill in c['fills']]
        weight = "CASE WHEN anchor.id=4 THEN CAST(NULL,'INT64') ELSE anchor.a_count END"
        prefix = 'MATCH (anchor:Anchor)-[:S]->(right:Right) WHERE anchor.a_count>0 '
        queries = {'mixed': prefix + 'RETURN SUM(' + weight + ') AS n',
            'all-null': prefix + 'AND anchor.id=4 RETURN SUM(' + weight + ') AS n',
            'grouped': prefix + 'RETURN anchor.id AS id,SUM(' + weight + ') AS n ORDER BY id',
            'no-group': prefix + 'AND anchor.id=2 RETURN anchor.id AS id,SUM(' + weight + ') AS n',
            'ordinary-signed': 'MATCH (anchor:Anchor)-[:S]->(right:Right) RETURN SUM(anchor.value) AS n',
            'hidden': 'MATCH (anchor:Anchor)-[:S]->(right:Right) RETURN SUM(right.value) AS n',
            'distinct': prefix + 'RETURN SUM(DISTINCT anchor.a_count) AS n',
            'optional': 'MATCH (anchor:Anchor) OPTIONAL MATCH (anchor)-[:S]->(right:Right) '
                        'RETURN SUM(anchor.a_count) AS n'}
        for case in ('bags', 'no-right', 'empty'):
            with self.subTest(case=case):
                baseline = self.execute(commands(case) + first, queries, implicit=False)
                rewritten = self.execute(commands(case) + both, queries, implicit=True)
                for name in queries:
                    self.same_result(baseline[name], rewritten[name])
                self.assertEqual(baseline['no-group']['rows'], [])
                self.assertEqual(baseline['grouped']['rows'],
                                 [[1, 9], [4, None], [5, 2]] if case == 'bags' else [])
                if case == 'bags':
                    self.assertEqual(baseline['all-null']['rows'], [[None]])
                    self.assertEqual(baseline['mixed']['rows'], [[11]])
                # Empty-input SUM follows the engine's original runtime contract,
                # which need not equal an all-NULL nonempty input. The differential
                # comparison above deliberately does not impose SQL NULL behavior.


@unittest.skipUnless(BENCHMARK.is_file(), 'Build benchmark_index_queries')
class SequentialCountPersistedCatalogTests(Harness, unittest.TestCase):
    @unittest.skipUnless(PROBE.is_file(), 'Build check_index_rewrites')
    @patch.dict(os.environ, {'NEUG_INDEX_REWRITE_SEARCH_MODE': 'search'})
    def test_reopened_two_hop_count_catalog_keeps_public_count_proof(self):
        schema, candidates, setup, builds, queries, names = two_hop_hetionet_fixture()
        # Capability and cost selection are separate contracts. Without cost
        # statistics the metadata probe still demonstrates that both public
        # COUNT proofs compose from the original query.
        composed = self.probe(candidates, {'original': queries['original']},
                              declared_schema=schema)['original']
        self.assertTrue(composed['automatic_rewrite_success'], composed)
        self.assertTrue(set(names).issubset(self.reads(composed)[0]), composed)
        self.assertNotIn('EXTEND[', composed['logical_plan'], composed)
        product = f'SUM(anchor.`{names[0]}` * anchor.`{names[1]}`)'
        queries['explicit-both'] = ('MATCH (anchor:BiologicalProcess) RETURN '
            f'CASE WHEN {product} IS NULL THEN 0 ELSE {product} END AS count')
        with tempfile.TemporaryDirectory(prefix='sequential-count-persisted-') as directory:
            folder = Path(directory)
            database = folder / 'database'
            database.mkdir()
            (database / '.index-runtime-sandbox').write_text('unit-test owned disposable database\n')

            def invoke(stem, mutations, submitted, implicit):
                source, output = folder / (stem + '-input.json'), folder / (stem + '-output.json')
                source.write_text(json.dumps({'database': str(database), 'commands': mutations,
                    'runs': 2, 'warmup': 0, 'max_rows': 100, 'queries': [
                        {'id': name, 'cypher': query, 'capture_logical_plan': True, 'export_rows': True}
                        for name, query in submitted.items()]}))
                process = subprocess.run([str(BENCHMARK), str(source), str(output)],
                    capture_output=True, text=True, timeout=60,
                    env=runner_environment(implicit_rewrite=implicit))
                self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
                report = json.loads(output.read_text())
                self.assertTrue(report['complete'], report)
                result = {row['id']: row for row in report['queries']}
                for row in result.values():
                    self.assertTrue(row['ok'], row)
                    self.assertTrue(row['plan_capture_ok'], row)
                    self.assertEqual(row['plan_source'], 'opened_database_catalog')
                    self.assertEqual(Path(row['catalog_directory']).resolve(), database.resolve())
                    self.assertEqual(len(row['samples']), 2)
                    self.assertTrue(all(sample['ok'] for sample in row['samples']))
                    signatures = {(s['row_count'], s['result_sha256'], s['schema_sha256']) for s in row['samples']}
                    self.assertEqual(len(signatures), 1, row)
                return result

            baseline = invoke('create-baseline', setup, {'original': queries['original']}, False)['original']
            self.assertEqual(baseline['rows'], [[24]])  # Left count 2*3, right count 2*2.
            fresh = invoke('build-fresh-counts', builds, queries, True)
            self.assertTrue((database / 'catalog_indexes.shadow').is_file())
            # The writer process has closed/checkpointed. Both subsequent calls
            # reopen this same persisted catalog and perform no FILL commands.
            disabled = invoke('reopen-disabled', [], queries, False)
            reopened = invoke('reopen-implicit', [], queries, True)
            expected_signature = {(s['row_count'], s['result_sha256'], s['schema_sha256']) for s in baseline['samples']}
            for result in (fresh, disabled, reopened):
                for row in result.values():
                    self.same_result(baseline, row)
                    self.assertEqual({(s['row_count'], s['result_sha256'], s['schema_sha256'])
                                      for s in row['samples']}, expected_signature)
                    ready = row['ready_fill_indexes']
                    self.assertEqual(len(ready), 2, row)
                    self.assertTrue(all(index['state'] == 'READY' for index in ready))
                    self.assertTrue(all(any(name in index['target_columns'] for index in ready) for name in names))
                    self.assertTrue(all(any(column.startswith('__neug_fill_state_')
                                            for column in index['target_columns']) for index in ready), row)
            for phase, result in [('fresh', fresh), ('reopened', reopened)]:
                for name, row in result.items():
                    score, search = row['execution_cost'], row['index_rewrite_search']
                    self.assertTrue(score['supported'], (phase, name, row))
                    self.assertEqual(score['model'], 'execution-work-v2')
                    self.assertEqual(score['stage'], 'execution_preparation')
                    self.assertTrue(search['compared'], (phase, name, row))
                    self.assertTrue(search['complete'], (phase, name, row))
                    self.assertEqual(search['failures'], 0, (phase, name, row))
                    self.assertEqual(search['selected_work'], score['work'])
                    self.assertLessEqual(search['selected_work'], search['original_work'])
                # The original query must consider original, each one-index
                # prefix, and both orders of the two-index composition. A
                # cheap tiny graph may legitimately execute only one prefix.
                self.assertGreaterEqual(result['original']['index_rewrite_search']['alternatives'], 5)
            for name in queries:
                self.assertEqual(fresh[name]['logical_plan'], reopened[name]['logical_plan'])
                self.assertEqual(fresh[name]['execution_cost'], reopened[name]['execution_cost'])
                self.assertEqual(fresh[name]['index_rewrite_search'], reopened[name]['index_rewrite_search'])
            # Diagnose the actual persisted catalog without collecting any
            # execution sample. This mode must also reject setup commands.
            def snapshot():
                return {str(p.relative_to(database)): (p.read_bytes(), p.stat().st_mtime_ns)
                        for p in database.rglob('*') if p.is_file()}
            before = snapshot()
            source, output = folder / 'prepare-only-input.json', folder / 'prepare-only-output.json'
            request = {'database': str(database), 'prepare_only': True, 'commands': [],
                       'queries': [{'id': 'original', 'cypher': queries['original']}]}
            source.write_text(json.dumps(request))
            process = subprocess.run([str(BENCHMARK), str(source), str(output)],
                capture_output=True, text=True, timeout=60,
                env=runner_environment(implicit_rewrite=True))
            self.assertEqual(process.returncode, 0, process.stderr)
            report = json.loads(output.read_text())
            self.assertTrue(report['complete'])
            self.assertTrue(report['prepare_only'])
            self.assertFalse(report['executes_queries'])
            prepared = report['queries'][0]
            self.assertTrue(prepared['ok'], prepared)
            self.assertEqual(prepared['samples'], [])
            self.assertEqual(prepared['logical_plan'], reopened['original']['logical_plan'])
            self.assertEqual(prepared['execution_cost'], reopened['original']['execution_cost'])
            self.assertEqual(snapshot(), before)
            request['commands'] = ['CREATE NODE TABLE Forbidden(id INT64, PRIMARY KEY(id))']
            source.write_text(json.dumps(request))
            rejected = subprocess.run([str(BENCHMARK), str(source), str(output)],
                capture_output=True, text=True, timeout=60)
            self.assertNotEqual(rejected.returncode, 0)
            self.assertIn('prepare_only forbids', rejected.stderr)
            self.assertEqual(snapshot(), before)
            # The explicit composition executes against the persisted public
            # values with substitution disabled, independently of which route
            # the production cost selector prefers. Its typed result was
            # compared with the original above.
            explicit = disabled['explicit-both']
            self.assertTrue(all(prop in explicit['logical_plan'] for prop in names), explicit)
            self.assertNotIn('EXTEND[', explicit['logical_plan'], explicit)


if __name__ == '__main__':
    unittest.main()
