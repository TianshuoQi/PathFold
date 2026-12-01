"""Pure-Python proof rejection tests; no database or subprocess is opened."""
import copy
import unittest

from myscripts.index_candidate_domain_reads import enrich_domain_reads
from myscripts.index_candidate_domains import enrich_demand_domains
from myscripts.rewrite_index_query import render_query


QUERY = ('MATCH(a:PERSON)-[k:KNOWS]-(b:PERSON) WITH a,b,k WITH a,b,k '
         'OPTIONAL MATCH(a)-[l:LIKES]->(m:COMMENT:POST)-[c:CREATOR]->(b) '
         'RETURN a.id AS a,b.id AS b,count(m) AS n')


def fixture():
    def variable(name):
        return {'kind': 1, 'binding': name, 'name': '', 'type': 'NODE',
                'nullable': True, 'children': [], 'cypher': '`' + name + '`'}

    def prop(name):
        return {'kind': 2, 'binding': name, 'name': 'id', 'type': 'INT64',
                'nullable': True, 'children': [], 'cypher': '`' + name + '`.`id`'}

    aggregate = {'kind': 5, 'binding': '', 'name': 'COUNT', 'type': 'INT64',
                 'nullable': False, 'children': [variable('_m')], 'cypher': 'COUNT(`_m`)'}
    nodes = [{'binding': '_a', 'labels': ['PERSON']}, {'binding': '_b', 'labels': ['PERSON']},
             {'binding': '_m', 'labels': ['COMMENT', 'POST']}]
    rels = [{'binding': '_like', 'source': 0, 'destination': 2, 'types': ['LIKES'],
             'directed': True, 'recursive': False},
            {'binding': '_creator', 'source': 2, 'destination': 1, 'types': ['CREATOR'],
             'directed': True, 'recursive': False}]
    part = {'nodes': nodes, 'relationships': rels, 'aggregates': [aggregate],
            'input_bindings': ['_a', '_b', '_k'],
            'clauses': [{'optional': True, 'relationships': [0, 1], 'nodes': [0, 1, 2],
                         'bound_before': ['_a', '_b', '_k'], 'introduced': ['_m', '_like', '_creator'],
                         'predicates': []}]}
    candidate = {'id': 'base', 'definition_key': 'base', 'logical_definition_key': 'base',
                 'kind': 1, 'keys': ['n0', 'n2'],
                 'nodes': [{'binding': 'n0', 'labels': ['PERSON']},
                           {'binding': 'n1', 'labels': ['COMMENT', 'POST']},
                           {'binding': 'n2', 'labels': ['PERSON']}],
                 'columns': [{'kind': 1, 'type': 'INT64', 'structural_key': 'rows'}],
                 'source_query': ('MATCH(n0:PERSON)-[:LIKES]->(n1:COMMENT:POST)-[:CREATOR]->(n2:PERSON) '
                                  'RETURN n0 AS key_0,n2 AS key_1,COUNT(*) AS value_0'),
                 'storage': {'kind': 'derived_edge'},
                 'validation': {'semantic_proof': 'rule_checked_under_declared_contracts', 'source_binding': 'passed'}}
    read = {'bindings': {'_a': 'n0', '_m': 'n1', '_b': 'n2', '_like': 'e0', '_creator': 'e1'},
            'columns': {'rows': 0}, 'covered_relationships': [0, 1], 'optional': True,
            'null_bindings': ['_m', '_like', '_creator'], 'match_predicates': [],
            'clause': 0, 'carriers': [], 'no_match_projections': {}}
    use = {'scope': 'local', 'source': 'example/0/2', 'query_part_ref': 'example/0/2',
           'candidate_ids': ['base'], 'definitions': ['base'], 'reads': [read],
           'aliases': {'_a': 'a', '_b': 'b', '_k': 'k', '_m': 'm', '_like': 'l', '_creator': 'c'},
           'recoveries': [{'rule': 'R2b', 'reads': [0], 'aggregate': aggregate, 'required_columns': ['rows'],
                           'no_match_operand': {'kind': 0, 'nullable': True, 'cypher': 'NULL', 'children': []}}],
           'distinct': False, 'group_by': [prop('_a'), prop('_b')],
           'outputs': [prop('_a'), prop('_b'), aggregate],
           'remaining_relationships': [], 'remaining_filters': []}
    origin = {'nodes': nodes[:2], 'relationships': [{
        'binding': '_k', 'source': 0, 'destination': 1, 'types': ['KNOWS'],
        'directed': False, 'recursive': False, 'lower_bound': 1, 'upper_bound': 1}],
        'input_bindings': [], 'clauses': [{'optional': False, 'nodes': [0, 1], 'relationships': [0],
                                          'bound_before': [], 'introduced': ['_a', '_b', '_k'], 'predicates': []}]}
    return {'candidates': [candidate], 'uses': [use],
            'query_parts': {'example/0/0': origin,
                            'example/0/1': {'nodes': [], 'relationships': [], 'clauses': [],
                                            'input_bindings': ['_a', '_b', '_k']},
                            'example/0/2': part},
            'input': {'queries': [], 'limits': {'columns': 1},
                      'carriers': [{'kind': 'edge', 'relationship_type': 'KNOWS', 'source_labels': ['PERSON'],
                                    'destination_labels': ['PERSON'], 'unique_key': True,
                                    'preserves_group_presence': True, 'preserves_null': True}],
                      'constraints': {'relationships': [{'types': ['KNOWS'], 'unique_endpoints': True}]}}}


def alternatives(enumeration):
    return [u for u in enumeration['uses'] if u.get('demand_domain_read')]


def render_fixture():
    enriched = enrich_domain_reads(enrich_demand_domains(fixture()))
    candidates = {c['id']: copy.deepcopy(c) for c in enriched['candidates']}
    accesses = {}
    for candidate in candidates.values():
        if not candidate.get('derivation'):
            continue
        # This is a synthetic proof fixture, not an execution qualification.
        candidate['validation']['source_binding'] = 'passed'
        accesses[candidate['id']] = {'native_kind': 'edge', 'presence_property': 'present_' + candidate['id'],
                                     'value_properties': ['count_' + candidate['id']]}
    return alternatives(enriched), accesses, candidates


class DomainReadProofTests(unittest.TestCase):
    def test_valid_partial_and_full_reads_keep_one_region_and_the_original_carrier(self):
        uses, accesses, candidates = render_fixture()
        self.assertEqual(len(uses), 3)
        for use in uses:
            with self.subTest(reads=len(use['reads'])):
                result = render_query(QUERY, [use], accesses, candidates)
                self.assertEqual(result['status'], 'rewritten', result)
                self.assertEqual(result['cypher'].count(':KNOWS'), 1)
                self.assertEqual(result['cypher'].count('OPTIONAL MATCH'), 1 if len(use['reads']) == 1 else 0)
                self.assertIn('START_NODE(`k`)', result['cypher'])
                if len(use['reads']) == 2:
                    self.assertEqual(use['reads'][1]['covered_relationships'], [])
                    self.assertIn('AND NOT (START_NODE(`k`)', result['cypher'])

    def test_wrong_source_binding_embedding_is_rejected_during_generation_and_render(self):
        enriched = enrich_demand_domains(fixture())
        enriched['domain_read_obligations'][0]['query_key_bindings'].reverse()
        self.assertFalse(alternatives(enrich_domain_reads(enriched)))
        uses, accesses, candidates = render_fixture()
        broken = copy.deepcopy(uses[0])
        broken['demand_domain_read']['query_key_bindings'].reverse()
        result = render_query(QUERY, [broken], accesses, candidates)
        self.assertEqual(result['status'], 'unsupported', result)
        self.assertIn('source embedding', result['reason'])

    def test_absent_optional_or_dropped_carrier_cannot_generate_direction_reads(self):
        for mutation in ('absent', 'optional', 'dropped_between_with', 'dropped_at_read'):
            with self.subTest(mutation=mutation):
                source = fixture()
                if mutation == 'absent':
                    source['query_parts']['example/0/0']['relationships'] = []
                elif mutation == 'optional':
                    source['query_parts']['example/0/0']['clauses'][0]['optional'] = True
                elif mutation == 'dropped_between_with':
                    source['query_parts']['example/0/1']['input_bindings'].remove('_k')
                else:
                    part = source['query_parts']['example/0/2']
                    part['input_bindings'].remove('_k')
                    part['clauses'][0]['bound_before'].remove('_k')
                self.assertFalse(alternatives(enrich_domain_reads(enrich_demand_domains(source))))

    def test_current_scope_must_still_contain_the_original_carrier_at_render(self):
        uses, accesses, candidates = render_fixture()
        broken = copy.deepcopy(uses[0])
        part = broken['query_part']
        part['input_bindings'].remove('_k')
        part['clauses'][0]['bound_before'].remove('_k')
        result = render_query(QUERY, [broken], accesses, candidates)
        self.assertEqual(result['status'], 'unsupported', result)

    def test_rendered_carrier_must_equal_the_carrier_in_the_domain_proof(self):
        uses, accesses, candidates = render_fixture()
        broken = copy.deepcopy(next(u for u in uses if len(u['reads']) == 2))
        broken['demand_domain_read']['carrier_binding'] = '_other'
        broken['aliases']['_other'] = 'otherEdge'
        broken['query_part']['input_bindings'].append('_other')
        broken['query_part']['clauses'][0]['bound_before'].append('_other')
        query = QUERY.replace('WITH a,b,k WITH a,b,k',
                              'MATCH(x:PERSON)-[otherEdge:KNOWS]->(y:PERSON) '
                              'WITH a,b,k,otherEdge WITH a,b,k,otherEdge')
        result = render_query(query, [broken], accesses, candidates)
        self.assertEqual(result['status'], 'unsupported', result['status'])

    def test_stale_domain_obligations_cannot_bypass_origin_and_scope_checks(self):
        for mutation in ('absent', 'optional', 'dropped_between_with'):
            with self.subTest(mutation=mutation):
                enriched = enrich_demand_domains(fixture())
                if mutation == 'absent':
                    enriched['query_parts']['example/0/0']['relationships'] = []
                elif mutation == 'optional':
                    enriched['query_parts']['example/0/0']['clauses'][0]['optional'] = True
                else:
                    enriched['query_parts']['example/0/1']['input_bindings'].remove('_k')
                self.assertEqual(len(alternatives(enrich_domain_reads(enriched))), 0)

    def test_two_reads_of_the_same_direction_are_not_a_complete_partition(self):
        uses, accesses, candidates = render_fixture()
        broken = copy.deepcopy(next(u for u in uses if len(u['reads']) == 2))
        broken['candidate_ids'][1] = broken['candidate_ids'][0]
        broken['definitions'][1] = broken['definitions'][0]
        result = render_query(QUERY, [broken], accesses, candidates)
        self.assertEqual(result['status'], 'unsupported', result)
        self.assertIn('overlap', result['reason'])

    def test_unvalidated_source_is_rejected_even_with_a_valid_direction_proof(self):
        uses, accesses, candidates = render_fixture()
        for candidate in candidates.values():
            if candidate.get('derivation'):
                candidate['validation']['source_binding'] = 'pending'
        for use in uses:
            self.assertEqual(render_query(QUERY, [use], accesses, candidates)['status'], 'unsupported')

    def test_distinct_count_cannot_reuse_row_count_recovery(self):
        source = fixture()
        source['uses'][0]['recoveries'][0]['aggregate']['distinct'] = True
        self.assertFalse(alternatives(enrich_domain_reads(enrich_demand_domains(source))))
        uses, accesses, candidates = render_fixture()
        broken = copy.deepcopy(uses[0])
        broken['recoveries'][0]['aggregate']['distinct'] = True
        self.assertEqual(render_query(QUERY, [broken], accesses, candidates)['status'], 'unsupported')

    def test_a_second_read_cannot_cover_the_region_again(self):
        uses, accesses, candidates = render_fixture()
        broken = copy.deepcopy(next(u for u in uses if len(u['reads']) == 2))
        broken['reads'][1]['covered_relationships'] = broken['reads'][0]['covered_relationships'][:]
        self.assertEqual(render_query(QUERY, [broken], accesses, candidates)['status'], 'unsupported')


if __name__ == '__main__':
    unittest.main()
