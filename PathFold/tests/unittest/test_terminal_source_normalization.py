"""Original-SET derivation and provenance tests; no manual FILL definitions."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from myscripts.index_terminal_source_normalization import derive_terminal_edge_source
from myscripts.enumerate_bi_history import computation_registry
from myscripts.rewrite_index_query import signature


UPDATE = ("MATCH(a:STOP)-[r:LINK]->(b:STOP) "
          "OPTIONAL MATCH(a)-[:SEES]->(o:OBSERVATION) "
          "WITH r,count(o) AS n SET r.score=cast(n+1,'DOUBLE');")
LEGACY = ("MATCH(a:STOP)-[:LINK]->(b:STOP) "
          "OPTIONAL MATCH(a)-[:SEES]->(o:OBSERVATION) "
          "WITH a,b,count(o) AS n RETURN a,b,cast(n+1,'DOUBLE') AS score;")


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def derive(text=UPDATE):
    return derive_terminal_edge_source(text, expected_sha256=sha(text))


class TerminalSourceNormalizationTests(unittest.TestCase):
    def test_seed_distinct_precedes_witness_and_preserves_full_witness_bag(self):
        result = derive()
        self.assertLess(result['cypher'].index('WITH DISTINCT'), result['cypher'].index('OPTIONAL MATCH'))
        self.assertIn('count(o) AS n', result['cypher'])
        self.assertNotIn('count(DISTINCT', result['cypher'])
        self.assertFalse(result['external_uniqueness_required'])
        self.assertEqual(result['original_sha256'], sha(UPDATE))
        self.assertEqual(result['normalized_source_sha256'], sha(result['cypher']))
        self.assertEqual(result['aggregate_group_correspondence'], [
            {'stage': 0, 'original_group_keys': ['r'], 'normalized_group_keys': ['a', 'b']}])
        self.assertEqual(result['carrier']['relationship_type'], 'LINK')
        self.assertNotIn(' SET ', result['cypher'])

    def test_real_originals_derive_without_family_rules_or_external_constraints(self):
        root = next(parent for parent in Path(__file__).resolve().parents
                    if (parent / 'myscripts/rewrite_index_query.py').exists())
        directory = root / 'examples/cpp/query_templates/ldbc-bi'
        manifest = json.loads((directory / 'enumeration/manifest-with-provenance.json').read_text())
        for name, spec in manifest['computation_sources'].items():
            with self.subTest(name=name):
                text = (directory / spec['provenance']['file']).read_text()
                result = derive_terminal_edge_source(text, expected_sha256=spec['provenance']['sha256'])
                self.assertFalse(result['external_uniqueness_required'])
                self.assertIn('WITH DISTINCT', result['cypher'])
                self.assertEqual(result['property'], spec['catalog_projections'][0]['property'])
                self.assertTrue(result['aggregate_group_correspondence'])

    def test_retained_endpoints_and_quoted_identifiers_are_structural(self):
        text = UPDATE.replace('WITH r,', 'WITH a,r,b,').replace('STOP', '`Bus Stop`').replace('LINK', '`LINK TO`')
        result = derive(text)
        self.assertEqual(result['carrier']['source_label'], 'Bus Stop')
        self.assertEqual(result['carrier']['relationship_type'], 'LINK TO')
        self.assertIn('WITH a, b, count(o) AS n', result['cypher'])

    def test_hash_must_match_the_exact_original_update(self):
        for expected in (None, '', sha(UPDATE + ' ')):
            with self.subTest(expected=expected), self.assertRaises(ValueError):
                derive_terminal_edge_source(UPDATE, expected_sha256=expected)

    def test_multiple_assignments_parameters_and_partial_carrier_domains_rejected(self):
        queries = [UPDATE.replace('n+1', 'n+$delta'), UPDATE.replace(';', ',r.other=1;'),
                   UPDATE + ' RETURN 1;', UPDATE.replace('OPTIONAL MATCH', 'MATCH'),
                   UPDATE.replace('OPTIONAL MATCH', 'WHERE a.id>0 OPTIONAL MATCH'),
                   UPDATE.replace(' SET ', ' WHERE n>0 SET ')]
        for query in queries:
            with self.subTest(query=query), self.assertRaises(ValueError):
                derive(query)

    def test_physical_carrier_observations_and_alias_shadowing_rejected(self):
        queries = [UPDATE.replace('n+1', 'r.score+1'), UPDATE.replace('count(o)', 'count(r)'),
                   UPDATE.replace('WITH r,', 'WITH r AS other,'),
                   UPDATE.replace(' AS n', ' AS a'),
                   UPDATE.replace('WITH r,', 'WITH '),
                   UPDATE.replace('[:SEES]', '[:SEES {id:r.id}]')]
        for query in queries:
            with self.subTest(query=query), self.assertRaises(ValueError):
                derive(query)

    def test_extra_group_keys_and_final_witness_expansion_rejected(self):
        queries = [UPDATE.replace('count(o) AS n', 'o.id AS extra,count(o) AS n'),
                   UPDATE.replace('count(o) AS n', 'o.id AS n'),
                   UPDATE.replace(' SET ', ' OPTIONAL MATCH(a)-[:SEES]->(x:OBSERVATION) SET '),
                   UPDATE.replace(' SET ', ' OPTIONAL MATCH(a)-[:SEES]->(x:OBSERVATION) WITH r,count(x) AS n SET ')]
        for query in queries:
            with self.subTest(query=query), self.assertRaises(ValueError):
                derive(query)

    def test_nondeterministic_and_composite_aggregate_expressions_rejected(self):
        queries = [UPDATE.replace('n+1', 'rand()'), UPDATE.replace('n+1', '`rand`()'), UPDATE.replace('count(o)', 'count(o)+1'),
                   UPDATE.replace('count(o)', 'sum(rand())'), UPDATE.replace('count(o)', 'collect(o)')]
        for query in queries:
            with self.subTest(query=query), self.assertRaises(ValueError):
                derive(query)


class RegistryDerivationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / 'source.cypher').write_text(LEGACY)
        (self.root / 'original.cypher').write_text(UPDATE)
        self.spec = {'file': 'source.cypher', 'sha256': sha(LEGACY),
                     'parameter_types': {}, 'depends_on': [],
                     'provenance': {'file': 'original.cypher', 'sha256': sha(UPDATE)},
                     'required_constraints': {'unique_relationship_endpoints': ['LINK']},
                     'catalog_projections': [{'kind': 'edge', 'relationship_type': 'LINK',
                         'property': 'score', 'type': 'DOUBLE', 'key_columns': [0, 1], 'value_column': 2}]}
        self.manifest = {'templates': {'consumer': {'computation_sources': ['route']}},
                         'computation_sources': {'route': self.spec}}

    def test_registry_derives_from_original_and_retains_both_declared_hashes(self):
        registry, texts, owners = computation_registry(self.manifest, self.root)
        spec = registry['route']
        self.assertEqual(signature(texts['route']), signature(derive()['cypher']))
        self.assertEqual(spec['sha256'], sha(LEGACY))
        self.assertEqual(spec['provenance']['sha256'], sha(UPDATE))
        self.assertEqual(spec['declared_readonly_source']['cypher'], LEGACY)
        self.assertEqual(spec['automatic_source_normalization']['normalized_source_sha256'], sha(texts['route']))
        self.assertEqual(spec['required_constraints']['unique_relationship_endpoints'], [])
        self.assertEqual(owners['consumer'], ['route'])
        self.assertNotIn('automatic_source_normalization', self.spec)
        self.assertEqual((self.root / 'original.cypher').read_text(), UPDATE)

    def test_registry_rejects_changed_original_and_declared_wrong_output(self):
        (self.root / 'original.cypher').write_text(UPDATE + ' ')
        with self.assertRaises(ValueError):
            computation_registry(self.manifest, self.root)
        (self.root / 'original.cypher').write_text(UPDATE)
        self.spec['catalog_projections'][0]['property'] = 'other'
        with self.assertRaises(ValueError):
            computation_registry(self.manifest, self.root)

    def test_unsupported_original_is_explicit_and_does_not_invent_a_safe_source(self):
        text = UPDATE.replace('n+1', 'r.score+1')
        (self.root / 'original.cypher').write_text(text)
        self.spec['provenance']['sha256'] = sha(text)
        registry, texts, _ = computation_registry(self.manifest, self.root)
        self.assertEqual(texts['route'], LEGACY)
        self.assertEqual(registry['route']['automatic_source_normalization']['status'], 'unsupported')
        self.assertEqual(registry['route']['required_constraints']['unique_relationship_endpoints'], ['LINK'])

    def test_dependent_producers_keep_the_existing_contract(self):
        (self.root / 'prior.cypher').write_text('MATCH(a:STOP) RETURN a;')
        self.manifest['computation_sources']['prior'] = {
            'file': 'prior.cypher', 'sha256': sha('MATCH(a:STOP) RETURN a;'),
            'parameter_types': {}, 'depends_on': []}
        self.spec['depends_on'] = ['prior']
        registry, texts, owners = computation_registry(self.manifest, self.root)
        self.assertEqual(texts['route'], LEGACY)
        self.assertNotIn('automatic_source_normalization', registry['route'])
        self.assertEqual(owners['consumer'], ['prior', 'route'])

    def test_parameterized_producers_are_not_silently_specialized(self):
        self.spec['parameter_types'] = {'delta': 'INT64'}
        self.manifest['templates']['consumer']['parameter_types'] = {'delta': 'INT64'}
        registry, texts, _ = computation_registry(self.manifest, self.root)
        self.assertEqual(texts['route'], LEGACY)
        self.assertNotIn('automatic_source_normalization', registry['route'])


if __name__ == '__main__':
    unittest.main()
