"""Pure renderer tests; no database runner or SF1 data is used."""
import copy
import unittest
from unittest.mock import patch

from myscripts.index_native_materialization import native_realizations
from myscripts.rewrite_index_query import render_query


def fixture(optional=False, key_name='id', key_type='INT64'):
    def prop(binding, name, datatype='INT64'):
        return {'kind': 2, 'binding': binding, 'name': name, 'type': datatype,
                'nullable': False, 'children': [], 'cypher': f'`{binding}`.`{name}`'}

    candidate = {'id': 'mapping', 'definition_key': 'proved-root-mapping', 'kind': 4,
        'keys': ['n1'], 'nodes': [{'binding': 'n0', 'labels': ['Root']},
                                {'binding': 'n1', 'labels': ['Leaf', 'Root']}],
        'columns': [{'kind': 5, 'type': key_type, 'expression': prop('n0', key_name, key_type)}],
        'source_query': f'MATCH (s:Leaf:Root)-[:PARENT*0..]->(t:Root) '
                        f'RETURN DISTINCT s AS key_0,t.{key_name} AS value_0',
        'storage': {'kind': 'vertex', 'unique_key': True, 'resolves_destination_id': True,
                    'preserves_group_presence': True},
        'validation': {'semantic_proof': 'rule_checked_under_declared_contracts',
                       'source_binding': 'passed'}}
    clause = {'nodes': [0, 1], 'relationships': [0], 'optional': optional,
              'predicates': [], 'bound_before': ['_s'] if optional else []}
    part = {'nodes': [{'binding': '_s', 'labels': ['Leaf', 'Root']},
                      {'binding': '_t', 'labels': ['Root']}],
            'relationships': [{'binding': '_r', 'source': 0, 'destination': 1,
                               'types': ['PARENT'], 'directed': True, 'recursive': True,
                               'lower_bound': 0, 'upper_bound': 2**32 - 1}],
            'clauses': ([{'nodes': [0], 'relationships': [], 'optional': False,
                          'predicates': []}] if optional else []) + [clause],
            'input_bindings': []}
    read = {'bindings': {'_s': 'n1', '_t': 'n0', '_r': 'e0'},
            'covered_relationships': [0], 'optional': optional,
            'columns': {'destination-key': 0}, 'match_predicates': []}
    use = {'source': 'generic/0/0', 'scope': 'local', 'candidate_ids': ['mapping'],
           'definitions': [candidate['definition_key']], 'reads': [read],
           'aliases': {'_s': 'source', '_t': 'target'}, 'query_part': part,
           'remaining_relationships': [], 'remaining_filters': [], 'recoveries': [],
           'outputs': [prop('_s', 'id'), prop('_t', key_name, key_type), prop('_t', 'title', 'STRING')],
           'distinct': False}
    query = ('MATCH (source:Leaf:Root) OPTIONAL ' if optional else '') + \
            'MATCH (source:Leaf:Root)-[:PARENT*0..]->(target:Root) ' + \
            f'RETURN source.id AS sourceId,target.{key_name} AS targetId,target.title AS title'
    original = {'candidates': [candidate], 'uses': [use]}
    # Exercise the legacy scalar lookup reader independently of automatic
    # physical representation selection. New automatic native candidates use
    # association carriers; test_native_endpoint_pairs covers that production
    # conversion, while old typed scalar metadata must remain readable.
    with patch('myscripts.index_native_materialization.physical_realization',
               side_effect=lambda candidate, _primary=None, *, constraints=None: (copy.deepcopy(candidate), None)):
        native, accesses, _, rejected = native_realizations(original, {'Root': key_name, 'Leaf': 'id'})
    assert not rejected, rejected
    return query, native['uses'], accesses, {c['id']: c for c in native['candidates']}, original


class DestinationIdentityTests(unittest.TestCase):
    def render(self, fixture_value):
        query, uses, accesses, candidates, _ = fixture_value
        return render_query(query, uses, accesses, candidates, stage_count=1)

    def test_typed_source_and_destination_graph_objects_survive(self):
        result = self.render(fixture())
        self.assertEqual(result['status'], 'rewritten', result)
        query = result['cypher']
        self.assertIn('`source`:`Leaf`:`Root`', query)
        self.assertIn('`target`:`Root` {`id`: `source`.`iv_mapping-native_v0`}', query)
        self.assertIn('WHERE (`source`.`iv_mapping-native_present`)', query)
        self.assertIn('target.title AS', query)
        self.assertNotIn('PARENT', query)
        self.assertEqual(result['explicit_views'], ['mapping-native'])

    def test_non_id_string_primary_key_uses_catalog_witness(self):
        result = self.render(fixture(key_name='externalKey', key_type='STRING'))
        self.assertEqual(result['status'], 'rewritten', result)
        self.assertIn('`target`:`Root` {`externalKey`: `source`.`iv_mapping-native_v0`}', result['cypher'])

    def test_optional_prebound_source_rejected_for_current_engine_correlation(self):
        result = self.render(fixture(optional=True))
        self.assertEqual(result['status'], 'unsupported', result)
        self.assertIn('Current engine', result['reason'])
        self.assertIn('OPTIONAL correlation', result['reason'])

    def test_optional_residual_does_not_bypass_engine_restriction(self):
        value = fixture(optional=True)
        predicate = {'kind': 4, 'binding': '', 'name': '=', 'children': [],
                     'cypher': '`_t`.`title` = \'wanted\''}
        value[1][0]['reads'][0]['match_predicates'] = [predicate]
        result = self.render(value)
        self.assertEqual(result['status'], 'unsupported', result)
        self.assertIn('OPTIONAL correlation', result['reason'])

    def test_destination_graph_identity_can_be_projected(self):
        value = fixture()
        value = (value[0].replace('target.title AS title', 'target AS targetNode'), *value[1:])
        value[1][0]['outputs'][2] = {'kind': 1, 'binding': '_t', 'name': '',
                                     'type': 'NODE', 'children': [], 'cypher': '`_t`'}
        result = self.render(value)
        self.assertEqual(result['status'], 'rewritten', result)
        self.assertIn('target AS', result['cypher'])

    def test_multilabel_destination_scalar_id_is_rejected(self):
        value = fixture()
        value[3]['mapping-native']['nodes'][0]['labels'].append('OtherRoot')
        result = self.render(value)
        self.assertEqual(result['status'], 'unsupported', result)
        self.assertIn('one destination label', result['reason'])

    def test_missing_or_altered_identity_proofs_are_rejected(self):
        mutations = (
            lambda v: v[2]['mapping-native'].pop('destination_identity'),
            lambda v: v[2]['mapping-native']['destination_identity'].update(property='wrong'),
            lambda v: v[3]['mapping-native']['storage'].update(unique_key=False),
            lambda v: v[3]['mapping-native']['storage'].update(resolves_destination_id=False),
            lambda v: v[3]['mapping-native']['columns'][0].update(kind=0),
            lambda v: v[3]['mapping-native']['columns'][0]['expression'].update(nullable=True),
            lambda v: v[3]['mapping-native']['validation'].update(source_binding='unknown'),
            lambda v: v[1][0]['reads'][0].update(columns={}),
            lambda v: v[1][0]['query_part']['nodes'][1].update(labels=['OtherRoot']),
        )
        for mutate in mutations:
            with self.subTest(mutation=mutate):
                value = fixture()
                mutate(value)
                self.assertEqual(self.render(value)['status'], 'unsupported')

    def test_rows_backend_cannot_inherit_native_identity_proof(self):
        value = fixture()
        value[2]['mapping-native'] = {'row_label': 'Rows', 'key_relationship_types': ['REF'],
                                      'value_properties': ['value_0']}
        self.assertEqual(self.render(value)['status'], 'unsupported')

    def test_native_catalog_primary_key_mismatch_or_multiple_labels_rejected(self):
        original = fixture()[-1]
        native, accesses, builds, rejected = native_realizations(original, {'Root': 'other', 'Leaf': 'id'})
        self.assertIn('mapping-native', rejected)
        self.assertNotIn('mapping-native', accesses)
        self.assertNotIn('mapping-native', builds)
        multiple = copy.deepcopy(original)
        multiple['candidates'][0]['nodes'][0]['labels'].append('OtherRoot')
        _, accesses, builds, rejected = native_realizations(
            multiple, {'Root': 'id', 'OtherRoot': 'id', 'Leaf': 'id'})
        self.assertIn('mapping-native', rejected)
        self.assertNotIn('mapping-native', accesses)


if __name__ == '__main__':
    unittest.main()
