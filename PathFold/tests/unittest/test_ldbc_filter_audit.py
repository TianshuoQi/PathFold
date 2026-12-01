import copy
import unittest

from selection.ldbc_filter_audit import audit, classify_candidate, classify_predicate


def expr(kind, name='', children=(), **fields):
    return dict(kind=kind, name=name, children=list(children), **fields)


def country(value='China'):
    return expr(4, '=', [expr(2, 'name', binding='country'), expr(0, value, type='STRING', nullable=False)])


def candidate(identity='C', predicates=None, **fields):
    return dict(id=identity, kind=1, predicates=[] if predicates is None else predicates,
                source_query="MATCH (country:PLACE) RETURN country AS key_0, count(*) AS value_0", **fields)


class LiteralFilterAudit(unittest.TestCase):
    def test_data_literal_is_typed_structural_and_not_value_specific(self):
        china = classify_candidate(candidate(predicates=[country()]))
        india = classify_candidate(candidate(predicates=[country('India')]))
        self.assertEqual(china['classification'], 'literal_filtered')
        self.assertEqual(india['classification'], 'literal_filtered')
        self.assertNotEqual(china['definition_sha256'], india['definition_sha256'])

    def test_projection_literal_and_schema_label_are_not_data_filters(self):
        item = candidate(columns=[dict(expression=expr(0, 'China', type='STRING'))])
        self.assertEqual(classify_candidate(item)['classification'], 'no_literal_data_filter')
        label = expr(4, '=', [expr(4, 'LABEL', [expr(1, binding='c')]), expr(0, 'PLACE')])
        self.assertEqual(classify_predicate(label), 'schema_label_predicate')
        self.assertEqual(classify_candidate(candidate(predicates=[label]))['classification'], 'no_literal_data_filter')

    def test_or_remains_one_whole_evidence_predicate(self):
        predicate = expr(4, 'OR', [country(), country('India')])
        evidence = classify_candidate(candidate(predicates=[predicate]))['predicate_evidence']
        self.assertEqual(len(evidence), 1)
        self.assertEqual(evidence[0]['predicate'], predicate)

    def test_opaque_prefix_is_unknown_even_with_empty_local_predicates(self):
        item = candidate()
        item.update(kind=5, source_query="MATCH (c:PLACE) WHERE c.name='China' WITH c RETURN c")
        self.assertEqual(classify_candidate(item)['classification'], 'unknown')
        self.assertFalse(classify_candidate(item)['classification_complete'])

    def test_parameters_fail_but_literals_comments_and_quoted_identifiers_do_not(self):
        item = candidate()
        item['source_query'] = 'MATCH (c) WHERE c.name=$country RETURN c'
        self.assertEqual(classify_candidate(item)['classification'], 'invalid_runtime_parameter')
        item['source_query'] = "MATCH (`$country`) RETURN '$country' // $country"
        self.assertNotEqual(classify_candidate(item)['classification'], 'invalid_runtime_parameter')
        with self.assertRaisesRegex(ValueError, 'runtime parameters'):
            audit(dict(input=dict(queries=[dict(id='Q', cypher='RETURN $n')]), candidates=[]))

    def test_ablation_closes_dependencies_without_changing_workload_or_cost(self):
        enumeration = dict(candidates=[candidate('C', [country()]), candidate('D'), candidate('U')])
        problem = dict(candidates=[dict(id='C'), dict(id='D', requires=['C']), dict(id='U')], queries=[
            dict(id='Q', frequency=123, baseline_cost=99, plans=[dict(id='filtered', requires=['D'], cost=1),
                                                              dict(id='plain', requires=['U'], cost=3)])])
        before = copy.deepcopy(problem)
        result = audit(enumeration, problem=problem, selections=[dict(method='density', selected=['D'])])
        self.assertEqual(result['ablation_proposal']['excluded_dependency_closure'], ['C', 'D'])
        self.assertEqual([row['plan_id'] for row in result['ablation_proposal']['affected_plans']], ['filtered'])
        self.assertEqual(result['selections'][0]['ablation_excluded_selected'], ['D'])
        self.assertEqual(result['selections'][0]['literal_filtered_selected'], [])
        self.assertEqual(problem, before)
        self.assertFalse(result['ablation_proposal']['selection_rerun'])

    def test_unknown_prefix_prevents_complete_ablation_claim(self):
        unknown = candidate('P')
        unknown['kind'] = 5
        result = audit(dict(candidates=[unknown]), problem=dict(candidates=[dict(id='P')], queries=[]))
        self.assertFalse(result['ablation_proposal']['complete_no_filter_ablation'])

    def test_incomplete_dependency_inventory_and_unknown_ast_cannot_claim_complete(self):
        with self.assertRaisesRegex(ValueError, 'dependency absent'):
            audit(dict(candidates=[candidate('C')]),
                  problem=dict(candidates=[dict(id='C', requires=['missing'])]))
        value = classify_candidate(candidate(predicates=[dict(children=[])]))
        self.assertEqual(value['classification'], 'unknown')
        self.assertFalse(value['classification_complete'])


if __name__ == '__main__':
    unittest.main()
