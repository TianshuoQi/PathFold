import unittest
from myscripts.index_execution_boundaries import preserve_match_boundaries
from myscripts.index_execution_costs import BOUNDARY_RULE, execution_job, normalize_read, prepare_native_boundaries


class ExecutionBoundariesTests(unittest.TestCase):
    def test_whole_workload_rule_normalizes_originals_and_indexed_reads(self):
        stats = {'selection_statistics': {'execution_plan_model': True,
                 'all_read_boundary_rule': BOUNDARY_RULE,
                 'query_parameters': {'q': {'x': 3}}}}
        for prefix in ('baseline:', 'indexed:'):
            source = 'MATCH(a:A) WHERE a.x=$x MATCH(a)-[:R]->(b:B) RETURN a,b'
            job = {'id': prefix + 'q', 'cypher': source, 'parameter_types': {'x': 'INT64'}}
            result = execution_job(job, 'q', stats)
            self.assertIn('WITH *', result['cypher'])
            self.assertNotIn('$x', result['cypher'])
            self.assertEqual(job['cypher'], source)
            self.assertEqual(result['execution_boundary_rule'], BOUNDARY_RULE)

    def test_deployment_read_normalization_matches_metadata(self):
        text = 'MATCH(a:A) MATCH(a)-[:R]->(b:B) RETURN a,b'
        result = execution_job({'cypher': text}, 'q', {'selection_statistics': {
            'execution_plan_model': True, 'all_read_boundary_rule': BOUNDARY_RULE}})
        self.assertEqual(normalize_read(text, BOUNDARY_RULE), result['cypher'])
        self.assertEqual(normalize_read(text), text)
        with self.assertRaisesRegex(ValueError, 'Unknown'):
            normalize_read(text, 'unknown')

    def test_execution_costing_rejects_a_probe_that_ignores_the_new_mode(self):
        from myscripts.estimate_bi_index_costs import validate_probe_preparation
        job = {'queries': [{'id': 'q', 'execution_plan': True}]}
        for stage in (None, 'before_optimizer'):
            with self.subTest(stage=stage), self.assertRaisesRegex(ValueError, 'rebuild the probe'):
                validate_probe_preparation(job, {'queries': [
                    {'id': 'q', 'ok': True, 'logical_plan_stage': stage}]})
        raw = {'queries': [{'id': 'q', 'ok': True, 'logical_plan_stage': 'execution_preparation'}]}
        self.assertIs(validate_probe_preparation(job, raw), raw)
        self.assertIs(validate_probe_preparation({'queries': [{'id': 'q'}]}, raw), raw)

    def test_fixed_values_are_bound_only_in_metadata_job(self):
        original = {'id': 'p', 'cypher': 'MATCH(n:N) WHERE n.x=$x RETURN n',
                    'parameter_types': {'x': 'INT64'}}
        stats = {'selection_statistics': {'execution_plan_model': True,
                 'query_parameters': {'q': {'x': 3}}}}
        actual = execution_job(original, 'q', stats)
        self.assertTrue(actual['execution_plan'])
        self.assertNotIn('$x', actual['cypher'])
        self.assertNotIn('parameter_types', actual)
        self.assertIn('$x', original['cypher'])

    def test_missing_request_parameters_are_explicit(self):
        job = {'id': 'p', 'cypher': 'RETURN $x', 'parameter_types': {'x': 'INT64'}}
        actual = execution_job(job, 'missing', {'selection_statistics': {'execution_plan_model': True}})
        self.assertFalse(actual['execution_plan'])
        self.assertEqual(actual['execution_plan_fallback'], 'no_fixed_parameter_context')
        self.assertEqual(actual['cypher'], job['cypher'])

    def test_typed_interval_binding_uses_the_declared_unit(self):
        job = {'id': 'p', 'cypher': 'RETURN $x', 'parameter_types': {'x': 'INTERVAL'}}
        stats = {'selection_statistics': {'execution_plan_model': True,
                 'query_parameters': {'q': {'x': 3}},
                 'query_parameter_specs': {'q': {'parameter_units': {'x': 'HOURS'}}}}}
        self.assertIn('3 HOURS', execution_job(job, 'q', stats)['cypher'])

    def test_generated_template_keeps_parameters_and_boundary_provenance(self):
        prepared = {'jobs': [{'id': 'j', 'cypher': 'MATCH(a:A) MATCH(b:B) WHERE b.x=$x RETURN a,b'}]}
        prepare_native_boundaries(prepared, {'selection_statistics': {'execution_plan_model': True}})
        job, = prepared['jobs']
        self.assertIn('WITH *', job['cypher'])
        self.assertIn('$x', job['cypher'])
        self.assertEqual(len(job['pre_boundary_cypher_sha256']), 64)

    def test_mandatory_filters_stay_with_their_clause(self):
        source = 'MATCH(a:A) WHERE a.x>1 MATCH(a)-[:R]->(b:B) WHERE b.y<3 RETURN a,b'
        result = preserve_match_boundaries(source)
        self.assertEqual(result, 'MATCH(a:A) WHERE a.x>1 WITH *\nMATCH(a)-[:R]->(b:B) WHERE b.y<3 RETURN a,b')

    def test_existing_projection_and_optional_scope_are_preserved(self):
        source = 'MATCH(a:A) WITH a MATCH(a)-[:R]->(b) OPTIONAL MATCH(b)-[:S]->(c) WHERE c.x>1 MATCH(b)-[:T]->(d) RETURN a,b,c,d'
        self.assertEqual(preserve_match_boundaries(source), source)

    def test_literals_comments_and_property_names_are_not_clauses(self):
        source = "MATCH(a:A {text:'MATCH'}) // MATCH fake\nWHERE a.match=1 RETURN a"
        self.assertEqual(preserve_match_boundaries(source), source)

    def test_identity_projection_is_idempotent(self):
        source = 'MATCH(a:A) MATCH(b:B) MATCH(c:C) WITH DISTINCT a,b,c MATCH(d:D) RETURN a,b,c,d'
        once = preserve_match_boundaries(source)
        self.assertEqual(once.count('WITH *'), 2)
        self.assertEqual(preserve_match_boundaries(once), once)


if __name__ == '__main__':
    unittest.main()
