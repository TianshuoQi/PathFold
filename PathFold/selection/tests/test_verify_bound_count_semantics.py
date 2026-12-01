"""Counterexamples for bound COUNT proofs; no database or execution is used.

The examples distinguish products of independently bound multiplicities. For
instance m(g,d1)=2 and m(g,d2)=3 contribute 6, while accidentally using the first
owner twice contributes 4. Graph expansion must not confuse these expressions.
"""
import copy
import unittest

from selection.verify_bound_count_semantics import (
    Unproved, Verifier, aggregate, graph_from_entities, statement_state,
)


TABLE_IDS = {'Gene': 1, 'Disease': 2, 'Compound': 3, 'Tissue': 4,
             'CountGD': 10, 'R': 101, 'T': 102, 'S': 103, 'H': 104}


def node(uid, label):
    return dict(kind='NODE', uid=uid, table_ids=[TABLE_IDS[label]],
                tables=[dict(id=TABLE_IDS[label], name=label)])


def rel(uid, src, dst, label, direction='SINGLE'):
    return dict(kind='REL', uid=uid, src=src, dst=dst, direction=direction,
                recursive=False, table_ids=[TABLE_IDS[label]],
                tables=[dict(id=TABLE_IDS[label], name=label)])


def prop(owner, name='n', table='CountGD'):
    return dict(kind='PROPERTY', type='INT64', owner_uid=owner,
                property=name, table_ids=[TABLE_IDS[table]], children=[])


def literal(value):
    return dict(kind='LITERAL', type='INT64', literal=dict(is_null=False, text=str(value)))


def guarded(expression, condition_expression=None):
    return dict(kind='CASE_ELSE', type='INT64',
                alternatives=[dict(when=dict(kind='IS_NULL', type='BOOL',
                                              children=[copy.deepcopy(condition_expression or expression)]),
                                   then=literal(0))],
                **{'else': copy.deepcopy(expression)})


def weighted_aggregate(fs, *, outer_guard=True):
    value = copy.deepcopy(fs[0])
    for factor in fs[1:]:
        value = dict(kind='SCALAR_FUNCTION', type='INT64', function='*',
                     children=[value, copy.deepcopy(factor)])
    expression = dict(kind='AGGREGATE_FUNCTION', uid='sum_aggregate', type='INT64', function='SUM',
                      distinct=False, children=[value])
    return guarded(expression) if outer_guard else expression


def make_state(nodes, relationships, fs=(), predicates=(), expression=None):
    graph, ns, rs = graph_from_entities(nodes, relationships)
    if expression is None:
        expression = (weighted_aggregate(fs) if fs else
                      dict(kind='AGGREGATE_FUNCTION', uid='count_aggregate', type='INT64', function='COUNT_STAR',
                           distinct=False, children=[]))
    return dict(graph=graph, nodes=ns, relationships=rs, predicates=list(predicates),
                aggregate=aggregate(expression))


def definition(cid, table, property_name, kind, keys, nodes, edges):
    return dict(id=cid, table=table, property=property_name, storage_kind=kind, keys=keys,
                nodes=nodes, edges=[dict(uid=f'e{i}', src=src, dst=dst, types=(label,), directed=False)
                                   for i, (src, dst, label) in enumerate(edges)],
                default_zero=kind == 'vertex', unique_key=True, complete_source=True)


def verifier():
    pair = definition('pair', 'CountGD', 'n', 'derived_edge', ['g', 'd'],
                      {'g': ('Gene',), 'd': ('Disease',)}, [('g', 'd', 'R')])
    degree = definition('degree', 'Gene', 'degree', 'vertex', ['g'],
                        {'g': ('Gene',), 'd': ('Disease',)}, [('g', 'd', 'R')])
    schema = dict(schema=dict(edge_types=[dict(type_name=label, vertex_type_pair_relations=[
        dict(source_vertex=src, destination_vertex=dst)])
        for label, src, dst in [('R', 'Gene', 'Disease'), ('T', 'Compound', 'Disease'),
                                ('S', 'Disease', 'Tissue'), ('H', 'Gene', 'Gene')]]))
    return Verifier({'pair': pair, 'degree': degree}, schema)


def residual_pair_example():
    """Original: c--T--d1--R--g--R--d2, two distinct carrier uses."""
    nodes = [node('c', 'Compound'), node('d1', 'Disease'), node('g', 'Gene'), node('d2', 'Disease')]
    original = make_state(nodes, [rel('t', 'c', 'd1', 'T'), rel('r1', 'g', 'd1', 'R'),
                                  rel('r2', 'g', 'd2', 'R')])
    rewritten_rels = [rel('t', 'c', 'd1', 'T'), rel('i1', 'g', 'd1', 'CountGD'),
                      rel('i2', 'g', 'd2', 'CountGD')]
    return nodes, rewritten_rels, original['graph']


def match_clause(nodes, relationships, predicate=None):
    return dict(kind='MATCH', optional=False, predicate=predicate,
                graphs=[dict(nodes=copy.deepcopy(nodes), relationships=copy.deepcopy(relationships))])


def statement(clauses, expression, computed=None):
    if computed is None:
        computed = expression['else'] if expression['kind'] == 'CASE_ELSE' else expression
    projection = dict(distinct=False, group_by=[], order_by=[], skip=None, limit=None,
                      expressions=[copy.deepcopy(expression)], aggregates=[copy.deepcopy(computed)])
    part = dict(updating_clause_count=0, predicate=None, reading_clauses=clauses, projection=projection)
    return dict(statement_type=0, single_queries=[dict(parts=[part])], pre_parts=[],
                pre_expressions=[], post_query=None, union_all=[])


class BoundCountSemanticCounterexamples(unittest.TestCase):
    def setUp(self):
        self.verifier = verifier()

    def prove(self, state, original):
        return self.verifier.prove_state(state, self.verifier.canonical_graph(original))

    def test_correct_residual_two_carriers_and_distinct_owner_factors(self):
        nodes, relationships, original = residual_pair_example()
        state = make_state(nodes, relationships, [prop('i1'), prop('i2')])
        result = self.prove(state, original)
        self.assertEqual(result['factor_counts'], {'pair': 2})
        self.assertEqual(result['residual_relationship_uids'], ['t'])
        self.assertEqual([f['owner_uid'] for f in result['factors']], ['i1', 'i2'])
        self.assertEqual(len(result['expanded_graph']['edges']), 3)

    def test_identical_printed_aliases_do_not_erase_distinct_owners(self):
        nodes, relationships, original = residual_pair_example()
        for relationship in relationships[1:]:
            relationship['raw_name'] = 'same_printed_alias'
        fs = [prop('i1'), prop('i2')]
        for factor in fs:
            factor['raw_name'] = 'same_printed_alias.n'
        self.prove(make_state(nodes, relationships, fs), original)

    def test_same_owner_square_is_correct_for_two_independent_parallel_edges(self):
        # m(g,d)^2 counts choices of two relationship occurrences, including
        # reusing the same stored edge under these independent MATCH clauses.
        nodes = [node('g', 'Gene'), node('d', 'Disease')]
        original = make_state(nodes, [rel('r1', 'g', 'd', 'R'), rel('r2', 'g', 'd', 'R')])['graph']
        state = make_state(nodes, [rel('i', 'g', 'd', 'CountGD')], [prop('i'), prop('i')])
        result = self.prove(state, original)
        self.assertEqual(result['factor_counts'], {'pair': 2})
        self.assertEqual(len(result['expanded_graph']['edges']), 2)

    def test_square_instead_of_distinct_owner_product_leaves_unweighted_carrier(self):
        nodes, relationships, original = residual_pair_example()
        state = make_state(nodes, relationships, [prop('i1'), prop('i1')])
        with self.assertRaisesRegex(Unproved, 'Unweighted carrier'):
            self.prove(state, original)

    def test_repeating_owner_factor_without_second_carrier_is_not_other_endpoint(self):
        nodes, relationships, original = residual_pair_example()
        state = make_state(nodes, relationships[:2], [prop('i1'), prop('i1')])
        with self.assertRaisesRegex(Unproved, 'not isomorphic'):
            self.prove(state, original)

    def test_missing_count_factor_cannot_treat_carrier_as_original_edge(self):
        nodes, relationships, original = residual_pair_example()
        with self.assertRaisesRegex(Unproved, 'Unweighted carrier'):
            self.prove(make_state(nodes, relationships, [prop('i1')]), original)

    def test_missing_residual_relation_changes_the_count(self):
        # Without c--T--d1, c contributes a Cartesian-product cardinality rather
        # than only its actual treatment matches.
        nodes, relationships, original = residual_pair_example()
        state = make_state(nodes, relationships[1:], [prop('i1'), prop('i2')])
        with self.assertRaisesRegex(Unproved, 'not isomorphic'):
            self.prove(state, original)

    def test_wrong_same_label_endpoint_is_detected(self):
        nodes, relationships, original = residual_pair_example()
        relationships[2]['dst'] = 'd1'
        state = make_state(nodes, relationships, [prop('i1'), prop('i2')])
        with self.assertRaisesRegex(Unproved, 'not isomorphic'):
            self.prove(state, original)

    def test_endpoint_label_mismatch_cannot_bind_a_gene_key_to_disease(self):
        nodes, relationships, original = residual_pair_example()
        relationships[1]['src'], relationships[1]['dst'] = 'd1', 'g'
        with self.assertRaisesRegex(Unproved, 'key domain'):
            self.prove(make_state(nodes, relationships, [prop('i1'), prop('i2')]), original)

    def test_bidirectional_carrier_cannot_stand_for_ordered_key_pair(self):
        nodes, relationships, original = residual_pair_example()
        relationships[1]['direction'] = 'BOTH'
        with self.assertRaisesRegex(Unproved, 'ordered pair'):
            self.prove(make_state(nodes, relationships, [prop('i1'), prop('i2')]), original)

    def test_zero_presence_filter_on_used_factor_is_semantics_preserving(self):
        nodes, relationships, original = residual_pair_example()
        predicate = dict(kind='NOT_EQUALS', type='BOOL', children=[prop('i1'), literal(0)])
        result = self.prove(make_state(nodes, relationships, [prop('i1'), prop('i2')], [predicate]), original)
        self.assertEqual(result['presence_predicates'], [dict(owner_uid='i1', property='n')])

    def test_filter_equal_to_zero_would_remove_every_positive_contribution(self):
        nodes, relationships, original = residual_pair_example()
        predicate = dict(kind='EQUALS', type='BOOL', children=[prop('i1'), literal(0)])
        with self.assertRaisesRegex(Unproved, 'Non-presence predicate'):
            self.prove(make_state(nodes, relationships, [prop('i1'), prop('i2')], [predicate]), original)

    def test_presence_filter_against_one_drops_valid_unit_multiplicity(self):
        nodes, relationships, original = residual_pair_example()
        predicate = dict(kind='NOT_EQUALS', type='BOOL', children=[prop('i1'), literal(1)])
        with self.assertRaisesRegex(Unproved, 'Presence predicate'):
            self.prove(make_state(nodes, relationships, [prop('i1'), prop('i2')], [predicate]), original)

    def test_presence_filter_on_unweighted_property_is_not_harmless(self):
        nodes, relationships, original = residual_pair_example()
        predicate = dict(kind='NOT_EQUALS', type='BOOL', children=[prop('i1', name='other_count'), literal(0)])
        with self.assertRaisesRegex(Unproved, 'weighted count owner'):
            self.prove(make_state(nodes, relationships, [prop('i1'), prop('i2')], [predicate]), original)

    def test_case_null_guard_must_test_the_same_bound_owner_as_its_else(self):
        nodes, relationships, _ = residual_pair_example()
        # CASE WHEN i2.n IS NULL THEN 0 ELSE i1.n END can erase i1's weight
        # based on a different binding, despite identical property spelling.
        with self.assertRaisesRegex(Unproved, 'different bound expressions'):
            make_state(nodes, relationships, [guarded(prop('i1'), prop('i2')), prop('i2')])

    def test_correct_nested_factor_null_guard_keeps_both_occurrences(self):
        nodes, relationships, original = residual_pair_example()
        state = make_state(nodes, relationships, [guarded(prop('i1')), guarded(prop('i2'))])
        result = self.prove(state, original)
        self.assertEqual([f['owner_uid'] for f in result['factors']], ['i1', 'i2'])

    def test_factor_property_physical_table_must_equal_owner_table(self):
        nodes, relationships, original = residual_pair_example()
        with self.assertRaisesRegex(Unproved, 'table differs'):
            self.prove(make_state(nodes, relationships, [prop('i1', table='R'), prop('i2')]), original)

    def test_unbound_owner_cannot_be_recovered_from_equal_printed_alias(self):
        nodes, relationships, original = residual_pair_example()
        factor = prop('missing_owner')
        factor['raw_name'] = 'i1.n'
        with self.assertRaisesRegex(Unproved, 'owner is not bound'):
            self.prove(make_state(nodes, relationships, [factor, prop('i2')]), original)

    def test_hiding_shared_join_node_breaks_degree_times_residual_edge(self):
        # Original sum is sum_g,d,t R(g,d)*S(d,t). Replacing R by degree(g)
        # while retaining unrelated S(d,t) gives sum_g degree(g) * sum_d,t S(d,t).
        # Example R(g,d1)=1, S(d2,t)=1, d1 != d2: original 0, incorrect result 1.
        nodes = [node('g', 'Gene'), node('d', 'Disease'), node('t', 'Tissue')]
        original = make_state(nodes, [rel('r', 'g', 'd', 'R'), rel('s', 'd', 't', 'S')])['graph']
        state = make_state(nodes, [rel('s', 'd', 't', 'S')], [prop('g', 'degree', 'Gene')])
        with self.assertRaisesRegex(Unproved, 'not isomorphic'):
            self.prove(state, original)

    def test_node_degree_is_valid_when_its_hidden_endpoint_is_not_reused(self):
        original_nodes = [node('g', 'Gene'), node('d', 'Disease')]
        original = make_state(original_nodes, [rel('r', 'g', 'd', 'R')])['graph']
        state = make_state([node('g', 'Gene')], [], [prop('g', 'degree', 'Gene')])
        result = self.prove(state, original)
        self.assertEqual(result['factor_counts'], {'degree': 1})

    def test_squared_node_degree_expands_two_distinct_hidden_bindings(self):
        nodes = [node('g', 'Gene'), node('d1', 'Disease'), node('d2', 'Disease')]
        original = make_state(nodes, [rel('r1', 'g', 'd1', 'R'), rel('r2', 'g', 'd2', 'R')])['graph']
        state = make_state([node('g', 'Gene')], [], [prop('g', 'degree', 'Gene')] * 2)
        expanded, _ = self.verifier.expand(state)
        self.assertEqual(len(expanded['nodes']), 3)
        self.assertNotEqual(expanded['edges'][0]['dst'], expanded['edges'][1]['dst'])
        self.prove(state, original)

    def test_isolated_original_node_contributes_multiplicity_and_cannot_disappear(self):
        nodes = [node('g', 'Gene'), node('d', 'Disease'), node('c', 'Compound')]
        original = make_state(nodes, [rel('r', 'g', 'd', 'R')])['graph']
        state = make_state(nodes[:2], [rel('i', 'g', 'd', 'CountGD')], [prop('i')])
        with self.assertRaisesRegex(Unproved, 'not isomorphic'):
            self.prove(state, original)

    def test_preserving_isolated_node_preserves_its_cartesian_multiplicity(self):
        nodes = [node('g', 'Gene'), node('d', 'Disease'), node('c', 'Compound')]
        original = make_state(nodes, [rel('r', 'g', 'd', 'R')])['graph']
        state = make_state(nodes, [rel('i', 'g', 'd', 'CountGD')], [prop('i')])
        self.prove(state, original)

    def test_unmodified_count_graph_is_a_valid_baseline(self):
        nodes, _, original = residual_pair_example()
        state = make_state(nodes, [rel('t', 'c', 'd1', 'T'), rel('r1', 'g', 'd1', 'R'),
                                   rel('r2', 'g', 'd2', 'R')])
        result = self.prove(state, original)
        self.assertEqual(result['factors'], [])
        self.assertEqual(result['empty_input_contract'], 'COUNT_star')


class BoundStatementIdentityCounterexamples(unittest.TestCase):
    def fixture(self, predicate_clause=None):
        nodes, relationships, _ = residual_pair_example()
        by_name = {n['uid']: n for n in nodes}
        predicate = dict(kind='NOT_EQUALS', type='BOOL', children=[prop('i2'), literal(0)])
        clauses = [match_clause([by_name[n] for n in ('c', 'd1', 'g')], relationships[:2],
                                predicate if predicate_clause == 0 else None),
                   match_clause([by_name[n] for n in ('g', 'd2')], relationships[2:],
                                predicate if predicate_clause == 1 else None)]
        return statement(clauses, weighted_aggregate([prop('i1'), prop('i2')]))

    def test_valid_ast_uses_actual_case_else_and_scalar_function_kinds(self):
        state = statement_state(self.fixture())
        self.assertEqual([f['owner_uid'] for f in state['aggregate']['factors']], ['i1', 'i2'])

    def test_predicate_cannot_reference_an_owner_from_a_later_match(self):
        with self.assertRaisesRegex(Unproved, 'later or unbound graph owner'):
            statement_state(self.fixture(predicate_clause=0))

    def test_predicate_can_reference_owner_bound_by_its_current_match(self):
        state = statement_state(self.fixture(predicate_clause=1))
        self.assertEqual(state['predicates'][0]['children'][0]['owner_uid'], 'i2')

    def test_projection_cannot_reference_a_different_aggregate_identity(self):
        ast = self.fixture()
        projection = ast['single_queries'][0]['parts'][0]['projection']
        projection['aggregates'][0]['uid'] = 'different_sum_aggregate'
        with self.assertRaisesRegex(Unproved, 'registered aggregate binding'):
            statement_state(ast)

    def test_same_node_uid_cannot_change_physical_table_between_clauses(self):
        ast = self.fixture()
        repeated = ast['single_queries'][0]['parts'][0]['reading_clauses'][1]['graphs'][0]['nodes'][0]
        self.assertEqual(repeated['uid'], 'g')
        repeated['table_ids'] = [999]
        repeated['tables'][0]['id'] = 999
        with self.assertRaisesRegex(Unproved, 'Inconsistent repeated node identity'):
            statement_state(ast)

    def test_case_null_guard_type_must_not_hide_a_different_result_type(self):
        ast = self.fixture()
        ast['single_queries'][0]['parts'][0]['projection']['expressions'][0]['type'] = 'DOUBLE'
        with self.assertRaisesRegex(Unproved, 'Unsupported CASE type'):
            statement_state(ast)

    def test_unknown_ast_kind_cannot_impersonate_a_product_by_function_name(self):
        ast = self.fixture()
        expression = ast['single_queries'][0]['parts'][0]['projection']['expressions'][0]
        product = expression['else']['children'][0]
        product['kind'] = 'PROPERTY'
        expression['alternatives'][0]['when']['children'][0] = copy.deepcopy(expression['else'])
        with self.assertRaisesRegex(Unproved, 'Product is not a scalar function'):
            statement_state(ast)

    def test_node_and_relationship_cannot_share_a_unique_identity(self):
        ast = self.fixture()
        ast['single_queries'][0]['parts'][0]['reading_clauses'][0]['graphs'][0]['relationships'][1]['uid'] = 'g'
        with self.assertRaisesRegex(Unproved, 'Node and relationship share a unique identity'):
            statement_state(ast)


if __name__ == '__main__':
    unittest.main()
