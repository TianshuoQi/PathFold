"""Native resource counts come from source frontier and emitted DDL only."""
import copy
import unittest

from selection.native_resources import (RESOURCE, apply_native_resources,
    native_resource_contract, validate_native_resources)


def schema(frontier=3):
    return dict(schema=dict(edge_types=[dict(type_name='R', type_id=0)], vertex_types=[]),
        native_label_capacity=dict(edge_label_frontier=frontier, active_edge_labels=1,
            maximum_edge_label_frontier=255, label_bits=8, source='opened_database_schema'))


def build(*targets):
    branches = [dict(target=target, ddl=['CREATE REL TABLE IF NOT EXISTS `' +
        target.replace('`', '``') + '`(FROM A TO B);']) for target in targets]
    return dict(branches=branches, commands=[command for row in branches for command in row['ddl']])


class NativeResources(unittest.TestCase):
    def test_public_pricing_preserves_resource_constraints_through_normalization(self):
        from selection.estimate import priced_problem
        from selection.tests.test_coverage_provenance import fixture
        enumeration, prepared, storage, costs = fixture()
        enumeration = apply_native_resources(enumeration, schema(254),
            {'base': build('X'), 'view': build('Y')})
        before = copy.deepcopy(enumeration)
        result = priced_problem(enumeration, prepared, storage, costs)
        self.assertEqual(result['resource_limits'], {RESOURCE: 1})
        self.assertEqual(result['resource_provenance'], enumeration['resource_provenance'])
        self.assertEqual([row['resources'] for row in result['candidates']],
                         [row['resources'] for row in enumeration['candidates']])
        from selection.optimizer import evaluate
        self.assertFalse(evaluate(result, ['base', 'view'])['feasible'])
        self.assertEqual(enumeration, before)

    def test_typed_branches_count_labels_and_property_columns_do_not(self):
        property_build = dict(branches=[dict(target='R', ddl=['ALTER TABLE R ADD v INT64 DEFAULT 0;'])],
            commands=['ALTER TABLE R ADD v INT64 DEFAULT 0;', 'FILL R(v) FROM (MATCH(a)-[:R]->(b) RETURN a,b,1);'])
        builds = {'a': build('A_B', 'A_C'), 'b': property_build, 'c': build('R')}
        contract = native_resource_contract(schema(), builds)
        self.assertEqual(contract['resource_limits'], {RESOURCE: 252})
        self.assertEqual(contract['candidate_resources'], {
            'a': {RESOURCE: 2}, 'b': {RESOURCE: 0}, 'c': {RESOURCE: 0}})
        self.assertEqual(contract['evidence']['source_unavailable_or_deleted_slots'], 2)
        self.assertFalse(contract['evidence']['uses_storage_prices'])

    def test_missing_frontier_does_not_infer_reclaimed_tombstone_slots(self):
        source = schema()
        del source['native_label_capacity']
        with self.assertRaisesRegex(ValueError, 'Physical edge_label_frontier evidence'):
            native_resource_contract(source, {})
        self.assertEqual(native_resource_contract(source, {}, edge_label_frontier=9)[
            'resource_limits'], {RESOURCE: 246})

    def test_effective_255_boundary_and_empty_selection(self):
        self.assertEqual(native_resource_contract(schema(255), {'a': build('A')})[
            'resource_limits'], {RESOURCE: 0})
        with self.assertRaisesRegex(ValueError, 'before deployment'):
            validate_native_resources(['a'], schema(255), {'a': build('A')})
        self.assertEqual(validate_native_resources([], schema(255), {'a': build('A')})[
            'projected_edge_label_frontier'], 255)
        self.assertEqual(validate_native_resources(['a'], schema(254), {'a': build('A')})[
            'projected_edge_label_frontier'], 255)
        with self.assertRaisesRegex(ValueError, 'uint8 frontier capacity'):
            native_resource_contract(schema(256), {})

    def test_source_evidence_and_target_ownership_must_agree(self):
        with self.assertRaisesRegex(ValueError, 'disagrees with source evidence'):
            native_resource_contract(schema(), {}, edge_label_frontier=4)
        with self.assertRaisesRegex(ValueError, 'outside the physical frontier'):
            native_resource_contract(schema(0), {})
        with self.assertRaisesRegex(ValueError, 'shared by multiple candidates'):
            native_resource_contract(schema(), {'a': build('X'), 'b': build('X')})
        changed = build('X')
        changed['branches'][0]['target'] = 'different'
        with self.assertRaisesRegex(ValueError, 'branch target differs'):
            native_resource_contract(schema(), {'a': changed})
        changed = build('X')
        changed['commands'].append('CREATE REL TABLE Y(FROM A TO B)')
        with self.assertRaisesRegex(ValueError, 'commands and typed branch'):
            native_resource_contract(schema(), {'a': changed})

    def test_apply_preserves_other_resources_prices_and_input_without_mutation(self):
        problem = dict(candidates=[dict(id='a', size_bytes=999, resources={'other': 2}),
            dict(id='b', size_bytes=2, requires=['a'])], resource_limits={'other': 3})
        before = copy.deepcopy(problem)
        builds = {'a': build('X', 'Y'), 'b': build('Z'), 'unused': build('U')}
        result = apply_native_resources(problem, schema(), builds)
        self.assertEqual(problem, before)
        self.assertEqual(result['resource_limits'], {'other': 3, RESOURCE: 252})
        self.assertEqual(result['candidates'][0]['resources'], {'other': 2, RESOURCE: 2})
        self.assertEqual(result['candidates'][1]['resources'], {RESOURCE: 1})
        self.assertEqual(result['candidates'][0]['size_bytes'], 999)
        self.assertEqual(result['candidates'][1]['requires'], ['a'])
        self.assertEqual(set(result['resource_provenance'][RESOURCE]['candidate_new_relation_targets']), {'a', 'b'})
        with self.assertRaisesRegex(ValueError, 'differs from physical source'):
            apply_native_resources(result, schema(4), builds)
        # Recheck actual current capacity before executing any DDL.
        with self.assertRaisesRegex(ValueError, 'before deployment'):
            validate_native_resources(['a', 'b'], schema(253), builds)
        self.assertEqual(validate_native_resources(['a', 'b'], schema(252), builds)[
            'resource_usage'], {RESOURCE: 3})

    def test_quoted_targets_and_unsupported_new_vertex_labels(self):
        contract = native_resource_contract(schema(), {'a': build('REL ` CREATE TABLE')})
        self.assertEqual(contract['candidate_resources']['a'], {RESOURCE: 1})
        with self.assertRaisesRegex(ValueError, 'only supports CREATE REL TABLE'):
            native_resource_contract(schema(), {'a': dict(branches=[], commands=[
                'CREATE NODE TABLE A(id INT64 PRIMARY KEY)'])})

    def test_packed_commands_cannot_hide_additional_labels(self):
        for first in ('CREATE REL TABLE X(FROM A TO B)', 'ALTER TABLE R ADD v INT64'):
            with self.subTest(first=first), self.assertRaisesRegex(ValueError, 'one statement per command'):
                native_resource_contract(schema(), {'a': dict(branches=[], commands=[
                    first + '; CREATE REL TABLE Hidden(FROM A TO B);'])})


if __name__ == '__main__':
    unittest.main()
