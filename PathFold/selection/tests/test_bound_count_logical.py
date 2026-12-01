"""Adversarial checks against a captured two-occurrence production COUNT plan."""
import copy
import json
from pathlib import Path
from types import SimpleNamespace
import unittest

from selection.verify_bound_count_semantics import Unproved, statement_state, verify_logical


class BoundCountLogicalTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        path = Path(__file__).with_name('fixtures') / 'bound_count_two_carriers.json'
        cls.fixture = json.loads(path.read_text())

    def setUp(self):
        self.plan = copy.deepcopy(self.fixture['plan'])
        self.state = statement_state(copy.deepcopy(self.fixture['statement']))
        self.verifier = SimpleNamespace(edge_domains={
            key: {tuple(pair) for pair in pairs}
            for key, pairs in self.fixture['edge_domains'].items()})

    def operators(self, kind):
        result, op = [], self.plan
        while op:
            if op['kind'] == kind:
                result.append(op)
            op = op['children'][0] if op['children'] else None
        return result

    def check(self):
        return verify_logical(self.plan, self.state, self.verifier)

    def rejects(self, message=None):
        with self.assertRaises(Unproved) as raised:
            self.check()
        if message:
            self.assertIn(message, str(raised.exception))

    def test_actual_repeated_carrier_plan_is_proved(self):
        proof = self.check()
        self.assertEqual(proof['status'], 'proved')
        self.assertEqual(len(set(proof['aggregate_factor_owners'])), 2)
        self.assertTrue(proof['projection_scopes_checked'])
        self.assertTrue(proof['get_v_endpoints_checked'])

    def test_wrong_factor_owner_cannot_hide_behind_same_expression_uid(self):
        aggregate = self.operators('AGGREGATE')[0]['aggregates'][0]
        product = aggregate['children'][0]
        first = product['children'][0]['else']
        product['children'][1]['owner_uid'] = first['owner_uid']
        self.rejects('different semantics')

    def test_wrong_projected_count_is_rejected(self):
        projection = self.operators('PROJECTION')[1]
        product = projection['expressions'][0]
        product['children'][1]['property'] = 'not_the_count_property'
        self.rejects('outside the checked COUNT operands')

    def test_directed_carrier_cannot_be_scanned_backwards(self):
        edge = next(op for op in self.operators('EXTEND') if op['relationship']['direction'] == 'SINGLE')
        edge['direction'] = 1 - edge['direction']
        self.rejects('wrong direction')

    def test_source_endpoint_flag_is_checked(self):
        edge = self.operators('EXTEND')[0]
        edge['extend_from_source'] = not edge['extend_from_source']
        self.rejects('source flag')

    def test_undirected_typed_edge_cannot_use_the_impossible_direction(self):
        edge = next(op for op in self.operators('EXTEND') if op['relationship']['direction'] == 'BOTH')
        edge['direction'] = 0  # Disease -> Compound is opposite the stored Compound -> Disease direction.
        self.rejects('omits a legal undirected orientation')

    def test_get_v_cannot_select_start_instead_of_end(self):
        self.operators('GET_V')[0]['get_v_option'] = 0
        self.rejects('selection disagrees')

    def test_get_v_cannot_bind_another_already_visited_endpoint(self):
        getvs = self.operators('GET_V')
        getvs[0]['node_id'] = copy.deepcopy(getvs[1]['node_id'])
        self.rejects('wrong relationship endpoint')

    def test_get_v_cannot_read_another_carrier_occurrence(self):
        getvs = self.operators('GET_V')
        getvs[0]['bound_rel_uid'] = getvs[1]['bound_rel_uid']
        self.rejects('current extension result')

    def test_vertex_extension_does_not_produce_relationship_property_owner(self):
        edge = next(op for op in self.operators('EXTEND') if op['extend_option'] == 1)
        edge['extend_option'] = 0
        # Retain a valid ITSELF getV so rejection must arise from unavailable
        # relationship property, not from the getV option mismatch alone.
        getv = next(op for op in self.operators('GET_V') if op['bound_rel_uid'] == edge['relationship']['uid'])
        getv['get_v_option'] = 4
        self.rejects('never produced or was projected away')

    def test_projection_drop_cannot_leave_aggregate_referring_to_removed_owners(self):
        projection = self.operators('PROJECTION')[1]
        zero = projection['expressions'][0]['children'][0]['alternatives'][0]['then']
        projection['expressions'] = [copy.deepcopy(zero)]
        self.rejects('never produced or was projected away')

    def test_aggregate_output_must_reference_the_computed_wire_identity(self):
        self.plan['expressions'][0]['uid'] = 'missing_aggregate_uid'
        self.plan['expressions'][0]['alias'] = ''
        self.rejects('computed aggregate UID')

    def test_scan_local_default_alias_cannot_move_to_the_other_carrier(self):
        edges = [op for op in self.operators('EXTEND') if op['relationship']['direction'] == 'SINGLE']
        filtered = next(op for op in edges if op.get('predicate'))
        other = next(op for op in edges if op is not filtered)
        filtered['predicate']['children'][0]['owner_uid'] = other['relationship']['uid']
        self.rejects('another entity')

    def test_unexamined_column_predicate_is_rejected(self):
        scan = self.operators('SCAN_NODE_TABLE')[0]
        scan['nonempty_column_predicate_sets'] = 1
        scan['column_predicate_sets'] = [{'empty': False}]
        self.rejects('Unexamined storage predicate')

    def test_missing_column_predicate_evidence_is_rejected(self):
        del self.operators('SCAN_NODE_TABLE')[0]['nonempty_column_predicate_sets']
        self.rejects('Missing storage predicate evidence')

    def test_seed_primary_key_filter_is_rejected(self):
        self.operators('SCAN_NODE_TABLE')[0]['scan_type'] = 1
        self.rejects('Restricted or primary-key seed scan')

    def test_node_identity_wire_must_belong_to_owner(self):
        self.operators('SCAN_NODE_TABLE')[0]['node_id']['uid'] = 'another_owner._ID'
        self.rejects('wire identity differs')

    def test_degree_extension_is_not_an_edge_bag_scan(self):
        self.operators('EXTEND')[0]['extend_option'] = 2
        self.rejects('Degree extension changes row multiplicity')


if __name__ == '__main__':
    unittest.main()
