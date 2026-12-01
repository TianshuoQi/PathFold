"""Coverage proofs must survive renamed IDs and reject semantic near misses."""
import copy
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest

import yaml

from myscripts import audit_manual_candidate_coverage as audit


ROOT = Path(__file__).resolve().parents[2]
SCHEMA_PATH = ROOT / 'tests/resources/ldbc/configs/graph-bi.yaml'
SCHEMA_DATA = yaml.safe_load(SCHEMA_PATH.read_text())


def unit(source, *, table='COMMENT', properties=('countValue',), types=('INT64',), dependencies=(), owners=()):
    if properties:
        ddl = ['ALTER TABLE ' + table + ' ADD IF NOT EXISTS ' + name + ' ' + typ + ' DEFAULT 0'
               for name, typ in zip(properties, types)]
    else:
        ddl = ['CREATE REL TABLE IF NOT EXISTS ' + table + '(FROM COMMENT TO POST)']
    return {'id': 'manual-expectation', 'name': 'expectation', 'table': table,
            'properties': list(properties), 'owners': list(owners), 'build_dependencies': list(dependencies),
            'schema_statements': ddl,
            'build_statement': 'FILL ' + table + '(' + ','.join(properties) + ') FROM (' + source + ')'}


def candidate(source, *, arity=1, kind='vertex', relation='', types=('INT64',), cid='renamable-id'):
    model = audit.parse_source(source, arity, audit.Schema(SCHEMA_DATA))
    return {'id': cid, 'source_query': source, 'definition_key': 'structure-' + audit.text_digest(source),
            'keys': model['keys'], 'nodes': [{'binding': name, 'labels': labels} for name, labels in model['nodes'].items()],
            'columns': [{'type': typ} for typ in types],
            'storage': {'kind': kind, 'relationship_type': relation},
            'validation': {'source_binding': 'pending', 'execution_equivalence': 'not_checked'}}


def run(unit_value, candidates, *, constraints=None, uses=(), queries=()):
    return audit.audit_coverage({'candidates': [unit_value]},
        {'candidates': candidates, 'uses': list(uses), 'input': {'constraints': constraints or {}, 'queries': list(queries)}},
        SCHEMA_DATA)['rows'][0]


class CoverageStructureTests(unittest.TestCase):
    def setUp(self):
        self.manual = unit('MATCH(m:COMMENT)<-[:LIKES]-(p:PERSON) RETURN m.id,count(p)')
        self.source = 'MATCH(x:PERSON)-[e:LIKES_PERSON_COMMENT]->(y:COMMENT) RETURN y AS key_0,COUNT(*) AS value_0'

    def test_schema_alias_alpha_rename_and_count_nonnull_normalize_without_fixed_id(self):
        auto = candidate(self.source, cid='completely-new-id')
        row = run(self.manual, [auto])
        self.assertEqual(row['definition_exists'], 'conditional')
        self.assertEqual(row['matches'][0]['automatic_id'], 'completely-new-id')
        recipe = row['matches'][0]['comparison_recipe']
        self.assertEqual(recipe['columns'][0]['manual_column'], 'countValue')
        self.assertEqual(recipe['columns'][0]['automatic_expression'], 'value_0')
        self.assertEqual(recipe['keys'][0]['labels'], ['COMMENT'])
        self.assertFalse(row['execution_validated'])
        self.assertFalse(row['read_plan_exists'])

    def test_unlabelled_endpoint_is_inferred_only_from_schema_relations(self):
        manual = unit('MATCH(m:Comment)-[:HASCREATOR]->(p) RETURN m.id,COUNT(p)')
        auto = candidate('MATCH(m:COMMENT)-[:HASCREATOR_COMMENT_PERSON]->(p:PERSON) RETURN m,COUNT(p)')
        self.assertTrue(run(manual, [auto])['matches'])
        wrong = candidate('MATCH(m:COMMENT)-[:ISLOCATEDIN]->(p:PLACE) RETURN m,COUNT(p)')
        self.assertFalse(run(manual, [wrong])['matches'])

    def test_optional_schema_inference_preserves_outer_union_domains(self):
        schema = audit.Schema(SCHEMA_DATA)
        source = ('MATCH(m:COMMENT:POST) OPTIONAL MATCH(f:FORUM)-[:CONTAINEROF]->(m) '
                  'RETURN m,COUNT(f)')
        model = audit.parse_source(source, 1, schema)
        self.assertEqual(model['nodes']['m'], ['COMMENT', 'POST'])
        mandatory = audit.parse_source(source.replace('OPTIONAL MATCH', 'MATCH'), 1, schema)
        self.assertEqual(mandatory['nodes']['m'], ['POST'])
        nullable = audit.parse_source(
            'MATCH(a:PERSON) OPTIONAL MATCH(a)-[:LIKES]->(m:COMMENT:POST) WITH a,m '
            'OPTIONAL MATCH(f:FORUM)-[:CONTAINEROF]->(m) RETURN a,COUNT(f)', 1, schema)
        self.assertEqual(nullable['nodes']['m'], ['COMMENT', 'POST'])
        with self.assertRaises(audit.Unsupported):
            audit.parse_source(source.replace('->(m)', '->(m:POST)'), 1, schema)

    def test_timestamp_constructor_matches_cast_without_losing_time(self):
        manual = unit("MATCH(m:COMMENT)<-[:LIKES]-(p:PERSON) "
                      "WHERE m.creationDate < TIMESTAMP('2011-05-19 00:00:00') RETURN m.id,count(p)")
        source = ('MATCH(x:PERSON)-[e:LIKES_PERSON_COMMENT]->(y:COMMENT) '
                  'WHERE y.creationDate < CAST("2011-05-19T00:00:00.000000", "TIMESTAMP") '
                  'RETURN y,COUNT(*)')
        self.assertTrue(run(manual, [candidate(source)])['matches'])
        self.assertFalse(run(manual, [candidate(source.replace('00:00:00.000000', '16:59:55.000000'))])['matches'])
        self.assertFalse(run(manual, [candidate(source.replace('00:00:00.000000', '00:00:00.000001'))])['matches'])

    def test_validated_presence_bit_is_not_an_extra_business_output(self):
        manual = unit('MATCH(p:PERSON) RETURN p.id,p.name,true', table='PERSON',
                      properties=('value', 'present'), types=('STRING', 'BOOL'))
        manual['schema_statements'] = ["ALTER TABLE PERSON ADD IF NOT EXISTS value STRING DEFAULT ''",
                                       'ALTER TABLE PERSON ADD IF NOT EXISTS present BOOL DEFAULT false']
        manual['presence'] = {'property': 'present', 'projection_index': 2,
                              'matched_value': True, 'default': False}
        auto = candidate('MATCH(p:PERSON) RETURN p AS key_0,p.name AS value_0', types=('STRING',))
        result = run(manual, [auto])
        self.assertTrue(result['matches'])
        self.assertEqual(result['manual_contract']['columns'], [{'name': 'value', 'type': 'STRING'}])
        self.assertTrue(result['manual_contract']['presence_protocol']['validated'])
        manual['build_statement'] = manual['build_statement'].replace(',true)', ',false)')
        self.assertFalse(run(manual, [auto])['matches'])

    def test_union_domain_cannot_count_as_an_independent_single_label_object(self):
        source = self.source.replace('LIKES_PERSON_COMMENT', 'LIKES_PERSON_COMMENT|LIKES_PERSON_POST').replace('y:COMMENT)', 'y:COMMENT:POST)')
        row = run(self.manual, [candidate(source)])
        self.assertEqual(row['definition_exists'], 'missing')
        self.assertEqual(row['known_gaps'], ['missing_independent_key_domain'])
        self.assertFalse(row['matches'])

    def test_unknown_metadata_cannot_overrule_wrong_domain_or_wrong_scalar(self):
        auto = candidate(self.source.replace('COUNT(*)', 'SUM(2)'))
        auto['manual_coverage'] = {'manual-expectation': 'proved'}
        auto['validation'] = {'source_binding': 'passed', 'execution_equivalence': 'passed'}
        row = run(self.manual, [auto])
        self.assertFalse(row['matches'])
        self.assertFalse(row['execution_validated'])
        wrong = candidate(self.source)
        wrong['nodes'][-1]['labels'] = ['POST']
        self.assertFalse(run(self.manual, [wrong])['matches'])

    def test_optional_null_count_is_not_count_star(self):
        auto = candidate('MATCH(y:COMMENT) OPTIONAL MATCH(x:PERSON)-[:LIKES]->(y) RETURN y,COUNT(*)')
        row = run(self.manual, [auto])
        self.assertFalse(row['matches'])
        nullable = audit.parse_source('MATCH(y:COMMENT) OPTIONAL MATCH(x:PERSON)-[:LIKES]->(y) RETURN y,COUNT(x)', 1, audit.Schema(SCHEMA_DATA))
        star = audit.parse_source('MATCH(y:COMMENT) OPTIONAL MATCH(x:PERSON)-[:LIKES]->(y) RETURN y,COUNT(*)', 1, audit.Schema(SCHEMA_DATA))
        self.assertNotEqual(audit.canonical(nullable, audit.Schema(SCHEMA_DATA))['values'],
                            audit.canonical(star, audit.Schema(SCHEMA_DATA))['values'])

    def test_carrier_restriction_is_not_a_derived_all_pairs_table(self):
        manual = unit('MATCH(a:PERSON)-[:KNOWS]->(b:PERSON) WITH a,b '
            'MATCH(a)-[:LIKES]->(m:COMMENT:POST)-[:HASCREATOR]->(b) RETURN a.id,b.id,count(m),sum(1)',
            table='KNOWS', properties=('forward', 'reverseAlias'), types=('INT64', 'INT64'))
        source = 'MATCH(a:PERSON)-[:LIKES]->(m:COMMENT:POST)-[:HASCREATOR]->(b:PERSON) RETURN a,b,COUNT(*)'
        row = run(manual, [candidate(source, arity=2, kind='derived_edge')])
        self.assertEqual(row['known_gaps'], ['missing_same_carrier_shared_unit'])
        row = run(manual, [candidate('MATCH(a:PERSON)-[:KNOWS]->(b:PERSON) WITH a,b ' + source,
                                     arity=2, kind='edge', relation='KNOWS')])
        self.assertEqual(row['definition_exists'], 'conditional')
        self.assertEqual([c['automatic_expression'] for c in row['matches'][0]['comparison_recipe']['columns']],
                         ['value_0', 'value_0'])

    def test_conditional_sum_case_and_count_aliases_have_complete_column_recipe(self):
        pattern = 'MATCH(a:PERSON)-[:KNOWS]->(b:PERSON) WITH a,b MATCH(a)<-[:HASCREATOR]-(c:COMMENT)-[:REPLYOF]->(t:COMMENT:POST)-[:HASCREATOR]->(b) '
        manual = unit(pattern + "RETURN a.id,b.id,count(c),sum(CASE label(t)='POST' WHEN TRUE THEN 1 ELSE 0 END),sum(1)",
            table='KNOWS', properties=('count', 'postCount', 'countAlias'), types=('INT64',) * 3)
        source = pattern + "RETURN a,b,COUNT(*),SUM(CASE WHEN label(t)='POST' THEN 1 ELSE 0 END)"
        row = run(manual, [candidate(source, arity=2, kind='edge', relation='KNOWS', types=('INT64', 'INT64'))])
        self.assertEqual(row['definition_exists'], 'conditional')
        self.assertEqual([c['automatic_expression'] for c in row['matches'][0]['comparison_recipe']['columns']],
                         ['value_0', 'value_1', 'value_0'])
        no_condition = candidate(pattern + 'RETURN a,b,COUNT(*)', arity=2, kind='edge', relation='KNOWS')
        self.assertFalse(run(manual, [no_condition])['matches'])

    def test_nested_and_parenthesized_case_keep_branch_semantics(self):
        environment = {'x': ('name', 'x'), 'y': ('name', 'y')}
        left = audit.expression('CASE (x > 0) WHEN TRUE THEN CASE y WHEN 0 THEN 2 ELSE 3 END ELSE 4 END', environment)
        right = audit.expression('CASE WHEN x > 0 THEN CASE WHEN y = 0 THEN 2 ELSE 3 END ELSE 4 END', environment)
        self.assertEqual(left, right)
        changed = audit.expression('CASE WHEN x > 0 THEN CASE WHEN y = 0 THEN 3 ELSE 2 END ELSE 4 END', environment)
        self.assertNotEqual(left, changed)

    def test_complete_optional_weight_matches_mandatory_formula_and_exact_default(self):
        pattern = ('(a:PERSON)-[:KNOWS]->(b:PERSON), '
                   '(a)<-[:HASCREATOR]-(m:COMMENT:POST)-[:REPLYOF]->(n:COMMENT:POST)-[:HASCREATOR]->(b) ')
        formula = 'CASE WHEN ROUND(40.0-SQRT(COUNT(m)),0)>1.0 THEN ROUND(40.0-SQRT(COUNT(m)),0) ELSE 1.0 END'
        manual = unit('MATCH ' + pattern + 'RETURN a.id,b.id,' + formula,
                      table='KNOWS', properties=('weight',), types=('DOUBLE',))
        manual['schema_statements'] = ['ALTER TABLE KNOWS ADD weight DOUBLE DEFAULT 10000000000000.0']
        source = ('MATCH(a:PERSON)-[:KNOWS]->(b:PERSON) OPTIONAL MATCH '
                  '(a)<-[:HASCREATOR]-(m:COMMENT:POST)-[:REPLYOF]->(n:COMMENT:POST)-[:HASCREATOR]->(b) '
                  'WITH a,b,COUNT(m) AS n RETURN a,b,CASE n WHEN 0 THEN 10000000000000.0 ELSE '
                  'CASE WHEN ROUND(40.0-SQRT(n),0)>1.0 THEN ROUND(40.0-SQRT(n),0) ELSE 1.0 END END')
        auto = candidate(source, arity=2, kind='edge', relation='KNOWS', types=('DOUBLE',))
        row = run(manual, [auto])
        self.assertTrue(row['matches'])
        self.assertEqual(row['matches'][0]['evidence']['rule'], 'parsed_optional_producer_matched_groups_and_exact_default')
        self.assertEqual(row['matches'][0]['evidence']['proved_missing_group_value'], 10000000000000.0)
        self.assertFalse(run(manual, [candidate(source.replace('40.0', '39.0'), arity=2,
                                                kind='edge', relation='KNOWS', types=('DOUBLE',))])['matches'])
        manual['schema_statements'] = ['ALTER TABLE KNOWS ADD weight DOUBLE DEFAULT 0.0']
        self.assertFalse(run(manual, [auto])['matches'])

    def test_optional_min_sentinel_does_not_conflate_present_null_with_absence(self):
        pattern = '(a)-[x:STUDYAT]->(u:ORGANISATION)<-[y:STUDYAT]-(b) '
        distance = 'CASE WHEN x.classYear>=y.classYear THEN x.classYear-y.classYear ELSE y.classYear-x.classYear END'
        manual = unit('MATCH(a:PERSON)-[:KNOWS]->(b:PERSON), ' + pattern +
                      'RETURN a.id,b.id,CAST(MIN(' + distance + ")+1,'DOUBLE')",
                      table='KNOWS', properties=('weight',), types=('DOUBLE',))
        manual['schema_statements'] = ['ALTER TABLE KNOWS ADD weight DOUBLE DEFAULT 10000000000000.0']
        source = ('MATCH(a:PERSON)-[:KNOWS]->(b:PERSON) OPTIONAL MATCH ' + pattern +
                  'WITH a,b,MIN(' + distance + ') AS distance RETURN a,b,'
                  "CASE WHEN distance IS NULL THEN 10000000000000.0 ELSE CAST(distance+1,'DOUBLE') END")
        auto = candidate(source, arity=2, kind='edge', relation='KNOWS', types=('DOUBLE',))
        self.assertFalse(run(manual, [auto])['matches'])
        matched = run(manual, [auto], constraints={'non_null_properties': {'STUDYAT': ['classYear']}})['matches']
        self.assertTrue(matched)
        self.assertIn('declared_non_null_properties:STUDYAT:classYear', matched[0]['conditions'])
        self.assertFalse(run(manual, [auto], constraints={'non_null_properties': {'STUDYAT': ['anotherProperty']}})['matches'])

    def test_extra_independent_column_cannot_hide_extra_space_in_same_budget_atom(self):
        auto = candidate(self.source + ',SUM(2) AS extra', types=('INT64', 'INT64'))
        row = run(self.manual, [auto])
        self.assertEqual(row['definition_exists'], 'missing')
        self.assertEqual(row['known_gaps'], ['missing_joint_columns_or_extra_storage'])

    def test_column_type_changes_and_predicate_literals_are_not_ignored(self):
        wrong_type = candidate(self.source, types=('DOUBLE',))
        self.assertFalse(run(self.manual, [wrong_type])['matches'])
        first = unit("MATCH(m:COMMENT)<-[:LIKES]-(p:PERSON) WHERE p.firstName='China' RETURN m.id,count(p)")
        bad = candidate(self.source.replace('RETURN', "WHERE x.firstName='US' RETURN"))
        self.assertFalse(run(first, [bad])['matches'])

    def test_distinct_edge_count_requires_row_uniqueness_premise(self):
        manual = unit('MATCH(p:PERSON)<-[:HASCREATOR]-(m:COMMENT:POST)<-[:LIKES]-(liker:PERSON) RETURN p.id,count(liker)', table='PERSON')
        auto = candidate('MATCH(x:PERSON)-[e:LIKES]->(m:COMMENT:POST)-[:HASCREATOR]->(p:PERSON) RETURN p,COUNT(DISTINCT e)')
        self.assertFalse(run(manual, [auto])['matches'])
        constraints = {'relationships': [{'types': ['HASCREATOR'], 'at_most_one_outgoing': True}]}
        row = run(manual, [auto], constraints=constraints)
        self.assertEqual(row['definition_exists'], 'conditional')
        self.assertTrue(any('at_most_one_outgoing' in c for c in row['matches'][0]['conditions']))

    def test_finite_path_bound_is_a_condition_not_universal_equality(self):
        manual = unit('MATCH(m:COMMENT)-[:REPLYOF*0..4294967295]->(p:POST) RETURN DISTINCT m.id,p.id',
                      table='ROOT_VIEW', properties=(), types=())
        auto = candidate('MATCH(a:COMMENT)-[:REPLYOF*0..]->(b:POST) RETURN DISTINCT a,b', arity=2, kind='derived_edge', types=())
        row = run(manual, [auto])
        self.assertEqual(row['definition_exists'], 'conditional')
        self.assertIn('all_relevant_path_lengths_at_most:4294967295', row['matches'][0]['conditions'])
        bounded = candidate(auto['source_query'].replace('*0..', '*3..5'), arity=2, kind='derived_edge', types=())
        self.assertFalse(run(manual, [bounded])['matches'])

    def test_recursive_bag_set_match_requires_unique_paths_not_only_destination(self):
        manual = unit('MATCH(m:COMMENT:POST)-[:REPLYOF*0..]->(p:POST) RETURN m.id,p.id',
                      table='ROOT_VIEW', properties=(), types=())
        auto = candidate('MATCH(a:COMMENT:POST)-[:REPLYOF*0..]->(b:POST) RETURN DISTINCT a,b',
                         arity=2, kind='derived_edge', types=())
        proof = {'source_labels': ['COMMENT', 'POST'], 'destination_labels': ['POST'],
                 'relationship_types': ['REPLYOF_COMMENT_COMMENT', 'REPLYOF_COMMENT_POST'],
                 'lower_bound': 0, 'upper_bound': 18446744073709551615,
                 'finite_matches': True, 'unique_destination': True}
        self.assertFalse(run(manual, [auto])['matches'])
        self.assertFalse(run(manual, [auto], constraints={'recursive_paths': [proof]})['matches'])
        proof['unique_path'] = True
        matched = run(manual, [auto], constraints={'recursive_paths': [proof]})['matches']
        self.assertTrue(matched)
        self.assertTrue(any(c.startswith('unique_recursive_path_per_typed_endpoint_pair:')
                            for c in matched[0]['conditions']))
        proof['finite_matches'] = False
        self.assertFalse(run(manual, [auto], constraints={'recursive_paths': [proof]})['matches'])

    def test_recursive_bag_set_proof_does_not_erase_other_join_multiplicity(self):
        schema = audit.Schema(SCHEMA_DATA, {'recursive_paths': [{
            'source_labels': ['COMMENT', 'POST'], 'destination_labels': ['POST'],
            'relationship_types': ['REPLYOF_COMMENT_COMMENT', 'REPLYOF_COMMENT_POST'],
            'lower_bound': 0, 'upper_bound': 18446744073709551615,
            'finite_matches': True, 'unique_path': True}]})
        source = ('MATCH(m:COMMENT:POST)-[:REPLYOF*0..]->(p:POST)<-[:LIKES]-(u:PERSON) '
                  'RETURN m,p')
        model = audit.parse_source(source, 2, schema)
        self.assertIsNone(audit.recursive_key_uniqueness(model, schema))

    def test_dropped_alias_reintroduced_by_match_has_distinct_graph_identity(self):
        schema = audit.Schema(SCHEMA_DATA)
        source = 'MATCH(a:PERSON)-[:LIKES]->(m:POST) WITH m MATCH(a:PERSON)-[:LIKES]->(m) RETURN m,COUNT(*)'
        first = audit.parse_source(source, 1, schema)
        self.assertEqual(len(first['nodes']), 3)
        source2 = 'MATCH(a:PERSON)-[:LIKES]->(m:POST) WITH a,m MATCH(a)-[:LIKES]->(m) RETURN m,COUNT(*)'
        second = audit.parse_source(source2, 1, schema)
        self.assertEqual(len(second['nodes']), 2)
        with self.assertRaisesRegex(audit.Unsupported, 'Unbound'):
            audit.parse_source('MATCH(a:PERSON),(m:POST) WITH m RETURN a,COUNT(*)', 1, schema)

    def test_declared_binding_and_uses_do_not_certify_execution_or_complete_read(self):
        auto = candidate(self.source)
        auto['validation'] = {'source_binding': 'passed', 'execution_equivalence': 'passed'}
        use = {'candidate_ids': [auto['id']], 'definitions': [auto['definition_key']],
               'reads': [{'columns': {'value_0': 0}}], 'source': 'query/0/0', 'scope': 'local'}
        row = run(self.manual, [auto], uses=[use])
        self.assertEqual(len(row['read_use_proposals']), 1)
        self.assertFalse(row['read_plan_exists'])
        self.assertFalse(row['execution_validated'])

    def test_parameters_mutations_and_volatile_expressions_are_rejected(self):
        schema = audit.Schema(SCHEMA_DATA)
        for source in ('MATCH(a:PERSON {id:$id}) RETURN a,COUNT(*)',
                       'CREATE(:PERSON) MATCH(a:PERSON) RETURN a,COUNT(*)',
                       'MATCH(a:PERSON) RETURN a,RAND()'):
            with self.subTest(source=source):
                with self.assertRaises(audit.Unsupported):
                    audit.parse_source(source, 1, schema)

    def test_isomorphism_limit_is_checked_before_materializing_permutations(self):
        schema = audit.Schema(SCHEMA_DATA)
        source = 'MATCH ' + ','.join('(n' + str(i) + ':PERSON)' for i in range(11)) + ' RETURN n0,COUNT(*)'
        model = audit.parse_source(source, 1, schema)
        with self.assertRaisesRegex(audit.Unsupported, 'limit'):
            audit.canonical(model, schema)

    def test_cli_exit_policy_keeps_conditional_and_execution_requirements_separate(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            enumeration = {'candidates': [candidate(self.source)], 'uses': [],
                           'input': {'schema': str(SCHEMA_PATH), 'queries': []}}
            automatic_file, manual_file = folder / 'automatic.json', folder / 'manual.json'
            automatic_file.write_text(json.dumps(enumeration))
            manual_file.write_text(json.dumps({'candidates': [self.manual]}))
            args = ['--enumeration', str(automatic_file), '--manual-catalog', str(manual_file),
                    '--output', str(folder / 'audit')]
            with redirect_stdout(io.StringIO()):
                self.assertEqual(audit.main(args + ['--require-all', 'definition']), 2)
                self.assertEqual(audit.main(args + ['--require-all', 'definition', '--allow-conditional']), 0)
                self.assertEqual(audit.main(args + ['--require-all', 'execution', '--allow-conditional']), 2)
            result = json.loads((folder / 'audit/audit.json').read_text())
            self.assertFalse(result['strict_subset_proved'])


if __name__ == '__main__':
    unittest.main()
