"""Offline producer catalog and exported prefix integration regressions."""
import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from myscripts.enumerate_bi_history import cypher_tokens

ROOT = Path(__file__).resolve().parents[2]
ENGINE = Path(os.environ.get('NEUG_ENUMERATION_ENGINE', ROOT / 'build/examples/cpp/enumerate_bi_history'))


@unittest.skipUnless(ENGINE.is_file(), 'build enumerate_bi_history first')
class EnumerationEngineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)
        source = {
            'id': 'producer', 'role': 'computation_source', 'depends_on': [],
            'cypher': 'MATCH (a:PERSON)-[:KNOWS]->(b:PERSON) RETURN a, b, 2.0 AS value',
            'parameter_types': {},
            'computation_source_spec': {'catalog_projections': [{
                'kind': 'edge', 'relationship_type': 'KNOWS', 'property': 'test_weight',
                'type': 'DOUBLE', 'key_columns': [0, 1], 'value_column': 2}]}}
        self.job = {
            'schema': str(ROOT / 'tests/resources/ldbc/configs/graph-bi.yaml'),
            'constraints': {'relationships': [{'types': ['KNOWS'], 'unique_endpoints': True}]},
            'limits': {'prefixes': True, 'columns': 8},
            'carriers': [{'kind': 'vertex', 'source_labels': ['PERSON'], 'unique_key': True,
                          'covers_all_keys': True, 'preserves_null': True, 'preserves_group_presence': True}],
            'queries': [
                {'id': 'consumer', 'cypher': 'MATCH (a:PERSON)-[k:KNOWS]->(b:PERSON) RETURN a, min(k.test_weight) AS w',
                 'parameter_types': {}, 'computation_source_query_ids': ['producer']}, source]}

    def run_job(self, job=None):
        (self.path / 'input.json').write_text(json.dumps(job or self.job))
        result = subprocess.run([str(ENGINE), str(self.path / 'input.json'), str(self.path / 'output.json')],
                                text=True, capture_output=True)
        output = json.loads((self.path / 'output.json').read_text()) if result.returncode == 0 else None
        return result, output

    def test_producer_output_is_available_only_in_offline_catalog(self):
        result, output = self.run_job()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any(row['status'] == 'bind_error' for row in output['coverage']))
        self.assertTrue(output['candidates'])
        consumer_uses = [use for use in output['uses'] if use['source'].startswith('consumer/')]
        self.assertTrue(consumer_uses)
        self.assertTrue(all(use['requires_computation_sources'] == ['producer'] for use in consumer_uses))
        for candidate in output['candidates']:
            self.assertEqual(candidate['validation']['source_binding'], 'passed')
            self.assertEqual(candidate['validation']['execution_equivalence'], 'not_checked_per_candidate')
            self.assertEqual(candidate['validation']['performance'], 'not_measured')
        job = copy.deepcopy(self.job)
        job['queries'].pop()
        result, output = self.run_job(job)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(output['coverage'][0]['status'], 'bind_error')

    def test_catalog_requires_real_bound_output_type_and_graph_keys(self):
        for field, value in [('type', 'INT64'), ('value_column', 10), ('key_columns', [0, 2])]:
            with self.subTest(field=field):
                job = copy.deepcopy(self.job)
                job['queries'][1]['computation_source_spec']['catalog_projections'][0][field] = value
                result, _ = self.run_job(job)
                self.assertNotEqual(result.returncode, 0)

    def test_catalog_requires_endpoint_uniqueness(self):
        self.job['constraints'] = {}
        result, _ = self.run_job()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('unique', result.stderr.lower())

    def test_dependencies_are_validated_and_order_independent(self):
        first = self.job['queries'][1]
        second = copy.deepcopy(first)
        second['id'] = 'a-dependent-source'
        second['depends_on'] = ['producer']
        second['cypher'] = 'MATCH (a:PERSON)-[k:KNOWS]->(b:PERSON) RETURN a, b, k.test_weight + 1.0 AS value'
        second['computation_source_spec']['catalog_projections'][0]['property'] = 'second_weight'
        self.job['queries'].insert(0, second)
        result, _ = self.run_job()
        self.assertEqual(result.returncode, 0, result.stderr)
        first['depends_on'] = ['a-dependent-source']
        result, _ = self.run_job()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Cyclic', result.stderr)

    def test_unknown_dependencies_and_duplicate_properties_are_rejected(self):
        job = copy.deepcopy(self.job)
        job['queries'][1]['depends_on'] = ['missing']
        self.assertNotEqual(self.run_job(job)[0].returncode, 0)
        duplicate = copy.deepcopy(self.job['queries'][1])
        duplicate['id'] = 'duplicate'
        self.job['queries'].append(duplicate)
        self.assertNotEqual(self.run_job()[0].returncode, 0)

    def test_updating_producer_is_rejected(self):
        self.job['queries'][1]['cypher'] = 'MATCH (a:PERSON)-[k:KNOWS]->(b:PERSON) SET k.test_weight = 2.0 RETURN a, b, 2.0'
        self.assertNotEqual(self.run_job()[0].returncode, 0)

    def test_exported_prefix_carries_exact_residual_and_budget_diagnostics(self):
        self.job['queries'] = [{'id': 'complex', 'cypher':
            'MATCH (p:PERSON)-[:KNOWS]->(q:PERSON) WITH p, count(DISTINCT q) AS n '
            'WHERE n > 0 RETURN p.id, 100.0 / (n + 1) AS score ORDER BY score DESC LIMIT 3'}]
        result, output = self.run_job()
        self.assertEqual(result.returncode, 0, result.stderr)
        uses = [u for u in output['uses'] if u.get('scope') == 'prefix']
        self.assertTrue(uses)
        self.assertTrue(all('residual_query' in u and 'replaced_through_part' in u for u in uses))
        self.assertTrue(any('WHERE n > 0' in u['residual_query'] for u in uses))
        self.assertTrue(any('ORDER BY score DESC LIMIT 3' in u['residual_query'] for u in uses))
        self.job['limits']['max_generated'] = 1
        result, output = self.run_job()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(any(row['truncated'] for row in output['coverage']))

    def test_runtime_parameters_stay_online_and_never_enter_candidate_sources(self):
        self.job['queries'] = [
            {'id': 'boundary', 'cypher':
             'MATCH (p:PERSON)-[:KNOWS]->(q:PERSON) WITH p,count(q) AS n '
             'WHERE n > $minimum RETURN p,n', 'parameter_types': {'minimum': 'INT64'}},
            {'id': 'inline', 'cypher':
             'MATCH (p:PERSON)-[:ISLOCATEDIN]->(c:PLACE)-[:ISPARTOF]->(country:PLACE {name:$country}) '
             'RETURN p.id', 'parameter_types': {'country': 'STRING'}},
            {'id': 'inside_aggregate', 'cypher':
             'MATCH (p:PERSON)-[:KNOWS]->(q:PERSON) '
             'RETURN p,count(CASE WHEN q.id > $minimum THEN 1 ELSE 0 END)',
             'parameter_types': {'minimum': 'INT64'}},
        ]
        result, output = self.run_job()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any(row['status'] in ('error', 'bind_error') for row in output['coverage']))
        self.assertTrue(output['candidates'])  # Avoid a vacuous empty-set check.
        for candidate in output['candidates']:
            self.assertFalse(any(kind == 'parameter' for kind, token in
                                 cypher_tokens(candidate['source_query'])), candidate['source_query'])
        residuals = [u.get('residual_query', '') for u in output['uses'] if u.get('scope') == 'prefix']
        self.assertTrue(any('$minimum' in text for text in residuals))

    def test_specialized_inputs_are_rejected_even_when_passed_directly_to_engine(self):
        for location in ('root', 'query'):
            job = copy.deepcopy(self.job)
            if location == 'root':
                job['history_metadata'] = {'parameter_mode': 'specialized'}
            else:
                job['queries'][0]['parameter_mode'] = 'specialized'
            result, _ = self.run_job(job)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('Specialized', result.stderr)

    def test_parameter_path_bound_is_excluded_but_fixed_path_prefix_is_kept(self):
        self.job['queries'] = [{'id': 'paths', 'cypher':
            'MATCH (p:PERSON)-[fixed:KNOWS*3..5]->(q:PERSON) '
            'WITH p,count(q) AS n '
            'MATCH (p)-[dynamic:KNOWS*1..2]->(r:PERSON) '
            'RETURN p,n,count(r) AS m'}]
        result, unrestricted = self.run_job()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(any('*1..2' in c['source_query'] for c in unrestricted['candidates']))
        self.job['queries'][0].update({'parameter_mode': 'shared', 'structural_parameters': ['maximum'],
                                      'structural_parameter_relationships': ['dynamic']})
        result, output = self.run_job()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any(c['status'] in ('bind_error', 'error') for c in output['coverage']))
        self.assertTrue(any('*3..5' in c['source_query'] for c in output['candidates']))
        self.assertFalse(any('*1..2' in c['source_query'] for c in output['candidates']))

    def test_fixed_china_literal_remains_eligible_for_materialization(self):
        self.job['queries'] = [{'id': 'constant', 'cypher':
            "MATCH (p:PERSON)-[:ISLOCATEDIN]->(c:PLACE)-[:ISPARTOF]->(country:PLACE) "
            "WHERE country.name='China' RETURN p,count(*) AS n"}]
        result, output = self.run_job()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(any("'China'" in c['source_query'] for c in output['candidates']))

    def test_extended_bi_history_shares_parameters_and_preserves_static_producers(self):
        examples = ROOT / 'examples/cpp/query_templates/ldbc-bi/enumeration'
        result = subprocess.run([
            sys.executable, str(ROOT / 'myscripts/enumerate_bi_history.py'),
            '--history', str(examples / 'synthetic-history-200.jsonl'),
            '--manifest', str(examples / 'manifest-with-provenance.json'),
            '--config', str(examples / 'coverage-config.json'),
            '--compact-history', '--engine', str(ENGINE),
            '--output', str(self.path / 'profile')], text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        output = json.loads((self.path / 'profile/result.json').read_text())
        self.assertFalse(any(row['status'] in ('error', 'bind_error') for row in output['coverage']))
        self.assertFalse(any(row['truncated'] for row in output['query_search']))
        self.assertEqual(output['workload_summary']['execution_count'], 200)
        self.assertEqual(output['workload_summary']['computation_source_instances'], 3)
        self.assertEqual(output['workload_summary']['query_variants'], 21)
        self.assertTrue(output['candidates'])
        for candidate in output['candidates']:
            self.assertFalse(any(kind == 'parameter' for kind, token in cypher_tokens(candidate['source_query'])))
            self.assertNotIn('MusicalArtist', candidate['source_query'])
            self.assertNotIn("'China'", candidate['source_query'])
        queries = {q['id']: q for q in output['input']['queries']}
        candidates = {c['definition_key']: c for c in output['candidates']}
        sources = {}
        for use in output['uses']:
            query = queries[use['source'].split('/')[0]]
            for template in query['templates']:
                sources.setdefault(template, []).extend(candidates[key] for key in use['definitions'])
        for template, required in {
                'bi15a': ['w + 1.0'],
                'bi19a': ['ROUND', 'SQRT'],
                'bi20': ['min(classYearDistance)', '10000000000000.0']}.items():
            with self.subTest(template=template):
                text = '\n'.join(c['source_query'] for c in sources[template]).lower()
                for fragment in required:
                    self.assertIn(fragment.lower(), text)
        for template in ('bi15a', 'bi19a', 'bi20'):
            self.assertTrue(any(c['kind'] == 5 and c['storage']['kind'] == 'edge'
                                and c['storage']['relationship_type'] == 'KNOWS'
                                for c in sources[template]))


if __name__ == '__main__':
    unittest.main()
