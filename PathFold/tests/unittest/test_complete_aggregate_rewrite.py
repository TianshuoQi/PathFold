"""Whole-group rewrite proofs only: no graph database or executor is used."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml

from myscripts.index_native_materialization import native_realizations
from myscripts.index_candidate_refinements import assign_candidate_ids
from myscripts.rewrite_index_query import render_query


ENGINE = Path(__file__).resolve().parents[2] / 'build/examples/cpp/enumerate_bi_history'
PLANNER = ENGINE.with_name('estimate_index_queries')


def fixture(name='AVG', kind=4, distinct=False):
    node = {'kind': 1, 'binding': '_a', 'type': 'NODE', 'cypher': '`_a`', 'children': []}
    operand = {'kind': 2, 'binding': '_b', 'name': 'score', 'type': 'DOUBLE',
               'cypher': '`_b`.`score`', 'children': []}
    agg = {'kind': 5, 'binding': '', 'name': name, 'type': 'DOUBLE', 'distinct': distinct,
           'children': [operand], 'cypher': name + '(' + ('DISTINCT ' if distinct else '') + operand['cypher'] + ')'}
    part = {'nodes': [dict(binding='_a', labels=['A'], primary_key='id', primary_key_type='INT64'),
                      dict(binding='_b', labels=['B'], primary_key='id', primary_key_type='INT64')],
            'relationships': [dict(binding='_r', source=0, destination=1, types=['R'], directed=True, recursive=False)],
            'clauses': [dict(optional=False, nodes=[0, 1], relationships=[0], predicates=[])],
            'aggregates': [agg], 'group_by': [node], 'input_bindings': []}
    candidate = {'id': 'complete', 'kind': 2, 'keys': ['n0'],
        'nodes': [dict(binding='n0', labels=['A']), dict(binding='n1', labels=['B'])],
        'storage': dict(kind='vertex', unique_key=True, preserves_group_presence=True),
        'columns': [dict(kind=kind, type='DOUBLE', distinct=distinct,
                        expression=dict(operand, binding='n1', cypher='`n1`.`score`'))],
        'validation': dict(semantic_proof='rule_checked_under_declared_contracts', source_binding='passed')}
    use = {'source': 'query/0/0', 'scope': 'local', 'candidate_ids': ['complete'],
        'reads': [dict(bindings={'_a': 'n0', '_b': 'n1', '_r': 'e0'}, covered_relationships=[0], optional=False)],
        'query_part': part, 'aliases': {'_a': 'a', '_b': 'b'}, 'group_by': [node],
        'outputs': [node, agg], 'remaining_relationships': [], 'remaining_filters': [],
        'recoveries': [], 'singleton_empty_input': True}
    access = dict(native_kind='vertex', presence_property='iv_present', value_properties=['iv_value'])
    query = 'MATCH (a:A)-[:R]->(b:B) RETURN a, ' + name + '(' + ('DISTINCT ' if distinct else '') + 'b.score) AS result'
    return query, [use], {'complete': access}, {'complete': candidate}


class CompleteAggregateRewriteTests(unittest.TestCase):
    def test_nonadditive_aggregates_read_the_exact_stored_group(self):
        for name, kind in [('AVG', 4), ('SUM', 3), ('MIN', 6), ('MAX', 7)]:
            for distinct in ([False, True] if name in ('AVG', 'SUM') else [False]):
                with self.subTest(name=name, distinct=distinct):
                    result = render_query(*fixture(name, kind, distinct))
                    self.assertEqual(result['status'], 'rewritten', result)
                    self.assertEqual(result['requires'], ['complete'])
                    self.assertIn('`iv_value`', result['cypher'])
                    self.assertIn('`iv_present`', result['cypher'])
                    self.assertNotIn(name + '(', result['cypher'])
                    self.assertNotIn(':`R`', result['cypher'])

    def test_primary_key_grouping_and_output_tail_are_preserved(self):
        query, uses, accesses, candidates = fixture()
        group = dict(kind=2, binding='_a', name='id', type='INT64', cypher='`_a`.`id`', children=[])
        uses[0]['group_by'] = uses[0]['query_part']['group_by'] = [group]
        uses[0]['outputs'][0] = group
        query = query.replace('RETURN a,', 'RETURN a.id AS key,') + ' ORDER BY result DESC LIMIT 5'
        result = render_query(query, uses, accesses, candidates)
        self.assertEqual(result['status'], 'rewritten', result)
        self.assertIn('a.id AS `key`', result['cypher'])
        self.assertIn('ORDER BY result DESC LIMIT 5', result['cypher'])

    def test_incomplete_or_nonunique_groups_decline_the_read(self):
        for mutation in ('input', 'optional', 'regroup', 'filter', 'nonunique', 'presence',
                         'extra_node', 'nonkey', 'no_singleton', 'missing_column', 'distinct_mismatch'):
            with self.subTest(mutation=mutation):
                query, uses, accesses, candidates = fixture()
                use, candidate = uses[0], candidates['complete']
                if mutation == 'input': use['query_part']['input_bindings'] = ['upstream']
                elif mutation == 'optional': use['reads'][0]['optional'] = True
                elif mutation == 'regroup': use['group_by'] = []
                elif mutation == 'filter': use['remaining_filters'] = [{'cypher': '`_b`.score > 0'}]
                elif mutation == 'nonunique': candidate['storage']['unique_key'] = False
                elif mutation == 'presence': candidate['storage']['preserves_group_presence'] = False
                elif mutation == 'extra_node': use['query_part']['nodes'].append(dict(binding='_c', labels=['A']))
                elif mutation == 'nonkey': use['group_by'] = [dict(kind=2, binding='_a', name='score', type='DOUBLE')]
                elif mutation == 'no_singleton': use['singleton_empty_input'] = False
                elif mutation == 'missing_column': candidate['columns'][0]['expression']['cypher'] = '`n1`.`other`'
                else: candidate['columns'][0]['distinct'] = True
                result = render_query(query, uses, accesses, candidates)
                self.assertEqual(result['status'], 'unsupported', result)


@unittest.skipUnless(ENGINE.is_file() and PLANNER.is_file(), 'build enumerate_bi_history and estimate_index_queries first')
class EnumeratedCompleteAggregateTests(unittest.TestCase):
    def test_generated_whole_groups_have_native_read_witnesses(self):
        # This executable creates only MetadataManager/Binder objects. Its
        # source checks never create graph storage or execute a query.
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            schema = {'name': 'complete_aggregate_metadata', 'id': '', 'description': '', 'schema': {'vertex_types': [
                {'type_name': label, 'type_id': index, 'primary_keys': ['id'],
                 'properties': [
                     {'property_id': 0, 'property_name': 'id', 'property_type': {'primitive_type': 'DT_SIGNED_INT64'}},
                     {'property_id': 1, 'property_name': 'score', 'property_type': {'primitive_type': 'DT_DOUBLE'}}]}
                for index, label in enumerate(('A', 'B'))], 'edge_types': [
                    {'type_name': 'R', 'type_id': 0, 'properties': [], 'vertex_type_pair_relations': [
                        {'source_vertex': 'A', 'destination_vertex': 'B', 'relation': 'MANY_TO_MANY'}]}]}}
            (root / 'schema.yaml').write_text(yaml.safe_dump(schema, sort_keys=False))
            queries = [dict(id=str(i), cypher='MATCH (a:A)-[:R]->(b:B) RETURN ' + group + ', ' + aggregate + ' AS result',
                            parameter_types={}) for i, (group, aggregate) in enumerate(
                                [('a', 'avg(b.score)'), ('a.id', 'avg(DISTINCT b.score)'),
                                 ('a.id', 'sum(DISTINCT b.score)')])]
            job = {'schema': str(root / 'schema.yaml'), 'queries': queries, 'constraints': {},
                   'limits': {'complete': True, 'columns': 8}, 'carriers': [
                       dict(kind='vertex', source_labels=['A'], unique_key=True, covers_all_keys=True,
                            preserves_null=True, preserves_group_presence=True)]}
            (root / 'input.json').write_text(json.dumps(job))
            result = subprocess.run([str(ENGINE), str(root / 'input.json'), str(root / 'output.json')],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            enumeration = json.loads((root / 'output.json').read_text())
            assign_candidate_ids(enumeration)
            native, accesses, builds, rejected = native_realizations(enumeration, {'A': 'id', 'B': 'id'})
            self.assertFalse(rejected)
            candidates = {c['id']: c for c in native['candidates']}
            complete = {cid for cid, c in candidates.items() if c['kind'] == 2}
            self.assertTrue(complete)
            witnessed, owners, planning_queries = set(), set(), []
            for use in native['uses']:
                if not complete.intersection(use['candidate_ids']):
                    continue
                use = dict(use, query_part=native['query_parts'][use['query_part_ref']])
                owner = use['source'].rsplit('/', 2)[0]
                query = next(q['cypher'] for q in queries if q['id'] == owner)
                rewritten = render_query(query, [use], accesses, candidates)
                self.assertEqual(rewritten['status'], 'rewritten', rewritten)
                witnessed.update(rewritten['requires'])
                owners.add(owner)
                planning_queries.append(dict(id='read:' + str(len(planning_queries)),
                    cypher=rewritten['cypher'], execution_plan=True))
            self.assertEqual(complete, witnessed)
            self.assertEqual(owners, {q['id'] for q in queries})
            # Declare physical columns in an isolated YAML catalog. Never
            # execute the emitted DDL/FILL, open a database or request costs
            # from measured data. The production planner checks each full read.
            properties = schema['schema']['vertex_types'][0]['properties']
            for cid in sorted(complete):
                self.assertEqual(candidates[cid]['storage']['kind'], 'vertex')
                for branch in builds[cid]['branches']:
                    for name, kind in [(name, 'DT_DOUBLE') for name in branch['value_columns']] + [
                            (branch['presence_column'], 'DT_BOOL')]:
                        if name:
                            properties.append(dict(property_id=len(properties), property_name=name,
                                                   property_type={'primitive_type': kind}))
            (root / 'schema.yaml').write_text(yaml.safe_dump(schema, sort_keys=False))
            stats = {'vertex_type_statistics': [dict(type_id=i, type_name=label, count=2)
                                                for i, label in enumerate(('A', 'B'))],
                     'edge_type_statistics': [dict(type_id=0, type_name='R', vertex_type_pair_statistics=[
                         dict(source_vertex='A', destination_vertex='B', count=2)])]}
            (root / 'stats.json').write_text(json.dumps(stats))
            planning_queries += [dict(q, id='original:' + q['id'], execution_plan=True) for q in queries]
            (root / 'plan-input.json').write_text(json.dumps(dict(schema=str(root / 'schema.yaml'),
                stats_path=str(root / 'stats.json'), queries=planning_queries)))
            planned = subprocess.run([str(PLANNER), str(root / 'plan-input.json'), str(root / 'plans.json')],
                                     capture_output=True, text=True)
            self.assertEqual(planned.returncode, 0, planned.stderr)
            plans = json.loads((root / 'plans.json').read_text())
            self.assertFalse(plans['executes_queries'])
            for plan in plans['queries']:
                self.assertTrue(plan['ok'], plan)
                self.assertEqual(plan['columns'][-1], {'name': 'result', 'type': 'DOUBLE'})


if __name__ == '__main__':
    unittest.main()
