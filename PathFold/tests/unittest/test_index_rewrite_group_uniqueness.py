import copy
import unittest

from myscripts.index_rewrite_group_uniqueness import single_outer_row, single_materialized_row
from myscripts.rewrite_index_query import read_access, render_query
from myscripts.index_native_materialization import native_realizations
import test_rewrite_index_query as fixtures
from test_rewrite_index_query import count_fixture, expr, aggregate


def mandatory_materialized_fixture():
    _, uses, _, candidates = count_fixture()
    candidate = candidates['likes']
    candidate.update(definition_key='likes')
    candidate['storage']['unique_key'] = True
    read = copy.deepcopy(uses[0]['reads'][0])
    read.update(optional=False, clause=0, covered_relationships=[0])
    group, count = [expr('_m')], aggregate('_liker')
    part = {'nodes': [{'binding': '_m', 'labels': ['Message']}, {'binding': '_liker', 'labels': ['Person']}],
        'relationships': [{'binding': '_edge0', 'source': 1, 'destination': 0,
                          'types': ['LIKES'], 'directed': True, 'recursive': False}],
        'clauses': [{'optional': False, 'nodes': [0, 1], 'relationships': [0], 'predicates': []}],
        'input_bindings': [], 'group_by': group, 'aggregates': [count], 'outputs': group + [count]}
    use = {'scope': 'local', 'source': 'simple/0/0', 'candidate_ids': ['likes'],
        'definitions': ['likes'], 'reads': [read], 'aliases': {'_m': 'message', '_liker': 'liker'},
        'remaining_relationships': [], 'remaining_filters': [], 'group_by': group,
        'outputs': group + [count], 'query_part': part, 'singleton_empty_input': True,
        'recoveries': [{'rule': 'R2b', 'aggregate': count, 'reads': [0], 'required_columns': ['rows']}]}
    enum = {'candidates': [candidate], 'uses': [use], 'input': {}}
    native, accesses, builds, failures = native_realizations(enum, {'Person': 'id', 'Message': 'id'})
    if failures:
        raise AssertionError(failures)
    query = ('MATCH(liker:Person)-[:LIKES]->(message:Message) '
             'WITH message,count(liker) AS n RETURN message.id AS id,n ORDER BY id')
    return query, native['uses'], accesses, {c['id']: c for c in native['candidates']}, builds


def proved_fixture():
    query, uses, accesses, candidates = count_fixture()
    constraints = {'relationships': [
        {'types': ['HASTAG'], 'unique_endpoints': True},
        {'types': ['CREATOR'], 'at_most_one_outgoing': True}],
        'unique_properties': {'Tag': ['name']}, 'non_null_properties': {'Tag': ['name']}}
    for use in uses:
        use['group_by'] = [expr('_p'), expr('_m')]
        use['query_part']['aggregates'] = [use['outputs'][-1]]
        use['grouping_context'] = {'constraints': copy.deepcopy(constraints)}
    pred = uses[0]['remaining_filters'][0]
    pred['children'][0]['type'] = 'STRING'
    pred['children'].append({'kind': 0, 'name': 'Music', 'nullable': False, 'type': 'STRING'})
    uses[0]['query_part']['predicates'] = [pred]
    uses[1]['grouping_context']['previous_part'] = {
        'aggregates': [uses[0]['outputs'][-1]], 'group_by': uses[0]['group_by'],
        'outputs': uses[0]['outputs']}
    return query, uses, accesses, candidates


class GroupUniquenessTests(unittest.TestCase):
    def test_complete_materialized_group_reads_its_count_without_regrouping(self):
        query, uses, accesses, candidates, builds = mandatory_materialized_fixture()
        self.assertTrue(single_materialized_row(uses[0], candidates, accesses))
        rendered = render_query(query, uses, accesses, candidates)
        self.assertEqual(rendered['status'], 'rewritten', rendered)
        self.assertNotIn('SUM(', rendered['cypher'])
        fixture = fixtures.RewriteExecutionTests()
        commands = fixture.commands()
        # Duplicate raw edges must contribute to the stored COUNT. The
        # optimization removes only regrouping of the unique summary rows.
        commands.append('MATCH(p:Person),(m:Message) WHERE p.id=1 AND m.id=1 CREATE(p)-[:LIKES]->(m)')
        baseline = fixture.run_job(commands, [{'id': 'baseline', 'cypher': query}])
        for build in builds.values():
            commands.extend(build['commands'])
        actual = fixture.run_job(commands, [{'id': 'rewrite', 'cypher': rendered['cypher']}])
        self.assertTrue(baseline['baseline'])
        self.assertEqual(actual['rewrite'], baseline['baseline'])

    def test_materialized_group_needs_complete_typed_keys_and_no_input_multiplicity(self):
        for mutation in ('input', 'no_singleton_proof', 'scalar_key', 'missing_key',
                         'extra_scan', 'optional', 'nonunique_storage', 'existing_edge'):
            with self.subTest(mutation=mutation):
                _, uses, accesses, candidates, _ = mandatory_materialized_fixture()
                use = uses[0]; cid = use['candidate_ids'][0]
                if mutation == 'input': use['query_part']['input_bindings'] = ['previous']
                elif mutation == 'no_singleton_proof': use.pop('singleton_empty_input')
                elif mutation == 'scalar_key': use['group_by'][0].update(kind=2, name='id', type='INT64')
                elif mutation == 'missing_key': use['group_by'] = []
                elif mutation == 'extra_scan': use['query_part']['nodes'].append({'binding': '_other', 'labels': ['Message']})
                elif mutation == 'optional': use['reads'][0]['optional'] = True
                elif mutation == 'nonunique_storage': candidates[cid]['storage']['unique_key'] = False
                else:
                    candidates[cid]['storage']['kind'] = accesses[cid]['native_kind'] = 'edge'
                self.assertFalse(single_materialized_row(use, candidates, accesses))

    def test_ranked_unique_count_keeps_a_plain_numeric_aggregate_column(self):
        query, uses, accesses, candidates, builds = mandatory_materialized_fixture()
        query = query.replace(' AS n RETURN', ' AS n ORDER BY n DESC,message.id ASC LIMIT 10 RETURN')
        rendered = render_query(query, uses, accesses, candidates)
        self.assertEqual(rendered['status'], 'rewritten', rendered)
        self.assertIn('SUM(', rendered['cypher'])
        self.assertNotIn('WHEN SUM(', rendered['cypher'])
        fixture = fixtures.RewriteExecutionTests()
        commands = fixture.commands()
        baseline = fixture.run_job(commands, [{'id': 'baseline', 'cypher': query}])
        for build in builds.values():
            commands.extend(build['commands'])
        actual = fixture.run_job(commands, [{'id': 'rewrite', 'cypher': rendered['cypher']}])
        self.assertEqual(actual['rewrite'], baseline['baseline'])
        # Ordering by a graph key rather than the count does not need this
        # physical materialization choice.
        by_id = query.replace('ORDER BY n DESC,message.id ASC', 'ORDER BY message.id ASC,n DESC')
        ordinary = render_query(by_id, uses, accesses, candidates)
        self.assertNotIn('SUM(', ordinary['cypher'])

    def test_missing_parallel_edge_contract_preserves_regrouping(self):
        _, uses, _, _ = proved_fixture()
        self.assertTrue(single_outer_row(uses[0]))
        uses[0]['grouping_context']['constraints']['relationships'][0]['unique_endpoints'] = False
        self.assertFalse(single_outer_row(uses[0]))

    def test_same_named_nonunique_tag_is_not_a_group_key(self):
        _, uses, _, _ = proved_fixture()
        uses[0]['grouping_context']['constraints']['unique_properties'] = {}
        self.assertFalse(single_outer_row(uses[0]))

    def test_previous_group_key_must_survive_the_boundary(self):
        _, uses, _, _ = proved_fixture()
        self.assertTrue(single_outer_row(uses[1]))
        uses[1]['group_by'] = [expr('_p')]
        self.assertFalse(single_outer_row(uses[1]))

    def test_disconnected_scan_cannot_be_dropped(self):
        _, uses, _, _ = proved_fixture()
        uses[0]['query_part']['nodes'].append({'binding': '_extra', 'labels': ['Person']})
        self.assertFalse(single_outer_row(uses[0]))

    def test_boolean_presence_guard_keeps_absence_test(self):
        candidate = {'keys': ['n'], 'nodes': [{'binding': 'n', 'labels': ['Person']}],
                     'columns': [{'type': 'INT64'}]}
        read = {'bindings': {'p': 'n'}, 'optional': False}
        access = {'native_kind': 'vertex', 'presence_property': 'present', 'value_properties': ['v']}
        guards = []
        patterns, _, missing = read_access(candidate, read, access, 'r', {}, presence_predicates=guards)
        self.assertEqual(patterns, ['(`p`:`Person`)'])
        self.assertEqual(guards, ['`p`.`present`'])
        self.assertIn('ELSE true', missing)

    def test_proved_regrouping_elimination_executes_with_zero_counts(self):
        query, uses, accesses, candidates = proved_fixture()
        rendered = render_query(query, uses, accesses, candidates)
        self.assertEqual(rendered['status'], 'rewritten', rendered)
        self.assertNotIn('SUM(', rendered['cypher'])
        fixture = fixtures.RewriteExecutionTests()
        # Give the second tag a different name so the unique-name contract is
        # true. Counts greater than one and missing groups both remain.
        commands = [c.replace("id:2,name:'Music'", "id:2,name:'Other'") for c in fixture.commands()]
        rows = fixture.run_job(fixture.materialize(commands, candidates), [
            {'id': 'original', 'cypher': query}, {'id': 'rewrite', 'cypher': rendered['cypher']}])
        self.assertEqual(rows['original'], rows['rewrite'])
        self.assertIn([2, 0, 0], rows['rewrite'])

    def test_nonunique_names_keep_duplicate_input_counts_in_execution(self):
        query, uses, accesses, candidates = proved_fixture()
        uses[0]['grouping_context']['constraints']['unique_properties'] = {}
        rendered = render_query(query, uses, accesses, candidates)
        self.assertIn('SUM(', rendered['cypher'])
        fixture = fixtures.RewriteExecutionTests()
        rows = fixture.run_job(fixture.materialize(fixture.commands(), candidates), [
            {'id': 'original', 'cypher': query}, {'id': 'rewrite', 'cypher': rendered['cypher']}])
        self.assertEqual(rows['original'], rows['rewrite'])
        self.assertIn([1, 4, 3], rows['rewrite'])

    def test_native_count_aliases_fuse_without_changing_aggregate_result(self):
        query, uses, _, candidates = proved_fixture()
        query = query.replace('RETURN message.id AS id,likeCount,replyCount ORDER BY id',
            'WITH person,SUM(likeCount) AS likes,SUM(replyCount) AS replies '
            'RETURN person.id AS id,likes,replies ORDER BY id')
        for candidate in candidates.values():
            candidate['definition_key'] = candidate['id']
        for use in uses:
            use['definitions'] = use['candidate_ids']
            use['query_part']['clauses'][-1]['bound_before'] = ['_m']
        enum = {'candidates': list(candidates.values()), 'uses': uses,
                'input': {'constraints': uses[0]['grouping_context']['constraints']},
                'query_parts': {'test/0/0': uses[1]['grouping_context']['previous_part']}}
        native, access, builds, rejected = native_realizations(enum, {'Person': 'id', 'Message': 'id', 'Tag': 'id'})
        self.assertFalse(rejected)
        result = render_query(query, native['uses'], access, {c['id']: c for c in native['candidates']})
        self.assertEqual(result['status'], 'rewritten', result)
        self.assertEqual(result['cypher'].count('WITH '), 1)
        fixture = fixtures.RewriteExecutionTests()
        commands = [c.replace("id:2,name:'Music'", "id:2,name:'Other'") for c in fixture.commands()]
        baseline = fixture.run_job(commands, [{'id': 'baseline', 'cypher': query}])
        for build in builds.values():
            commands.extend(build['commands'])
        rows = fixture.run_job(commands, [{'id': 'rewrite', 'cypher': result['cypher']}])
        self.assertEqual(rows['rewrite'], baseline['baseline'])
        self.assertEqual(rows['rewrite'], [[1, 3, 3]])


if __name__ == '__main__':
    unittest.main()
