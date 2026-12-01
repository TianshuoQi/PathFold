"""Pure metadata/compiler tests; no database, planner subprocess or timings."""
import copy
import hashlib
import json
from pathlib import Path
import unittest

from myscripts.index_online_request_costs import (
    compile_terminal_edge_update, estimate_complete_request, estimate_online_producer,
)


UPDATE = ("MATCH(a:STOP)-[r:LINK]->(b:STOP) "
          "OPTIONAL MATCH(a)-[:SEES]->(o:OBSERVATION) "
          "WITH a,b,r,count(o) AS n SET r.score=cast(n+1,'DOUBLE');")
SOURCE = ("MATCH(a:STOP)-[:LINK]->(b:STOP) "
          "OPTIONAL MATCH(a)-[:SEES]->(o:OBSERVATION) "
          "WITH a,b,count(o) AS n RETURN a,b,cast(n+1,'DOUBLE') AS score;")


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def source(update=UPDATE, query=SOURCE):
    return {'id': 'compute-route-weight', 'cypher': query, 'parameter_types': {},
            'depends_on': [], 'computation_source_spec': {
                'provenance': {'file': 'original-update.cypher', 'sha256': sha(update)},
                'catalog_projections': [{'kind': 'edge', 'relationship_type': 'LINK',
                                        'property': 'score', 'type': 'DOUBLE',
                                        'key_columns': [0, 1], 'value_column': 2}]}}


def carrier(count=4):
    return {'relationship_type': 'LINK', 'source_label': 'STOP', 'destination_label': 'STOP',
            'unique_endpoints': True, 'carrier_count': count, 'statistics_sha256': sha('test statistics')}


def model():
    return {'cost_unit': 'estimated_row_work', 'coefficient_assumption': 'All unit work coefficients are explicit uncalibrated ones.',
            'request_contract': {'scope': 'full_request', 'source_execution': 'once_per_request',
                                 'ordering': 'sequential_producers_then_consumer', 'read_your_writes': True,
                                 'offline_build_and_maintenance': 'excluded',
                                 'transaction_mode': 'statement_transactions',
                                 'transaction_assumption': 'One producer statement transaction, redo/undo per assignment.'},
            'coefficients': {name: 1 for name in (
                'property_lookup', 'current_carrier_lookup', 'reverse_adjacency_probe', 'endpoint_carrier_probe',
                'scalar_write', 'transaction_record', 'producer_dispatch', 'producer_commit', 'handoff', 'consumer_dispatch')}}


def lookup():
    return {'basis': 'Explicit assumed uniform indegree 3 and one scalar storage copy.',
            'reverse_probes_per_assignment': 3, 'scalar_write_copies': 1,
            'transaction_records_per_assignment': 2, 'commits_per_producer': 1,
            'endpoint_probes_per_assignment': 2}


def read(compiled, work=100, rows=1, normalized=False):
    return {'cypher_sha256': compiled['normalized_source_sha256' if normalized else 'read_sha256'],
            'cost_unit': 'estimated_row_work', 'work': work, 'rows': rows}


class OriginalUpdateCompilerTests(unittest.TestCase):
    def test_generic_source_keeps_original_identity_grouping_and_rhs(self):
        c = compile_terminal_edge_update(source(), UPDATE, carrier())
        self.assertIn('WITH a,b,r,count(o) AS n', c['read_cypher'])
        self.assertIn("RETURN `r` AS __online_carrier, cast(n+1,'DOUBLE') AS __online_value", c['read_cypher'])
        self.assertNotIn(' SET ', c['read_cypher'])
        self.assertEqual(c['assignment_rows'], 4)

    def test_actual_three_declared_originals_compile_without_database(self):
        root = Path(__file__).resolve().parents[2] / 'examples/cpp/query_templates/ldbc-bi'
        manifest = json.loads((root / 'enumeration/manifest-with-provenance.json').read_text())
        for sid, spec in manifest['computation_sources'].items():
            with self.subTest(source=sid):
                q = {'id': sid, 'cypher': (root / spec['file']).read_text(),
                     'parameter_types': spec['parameter_types'], 'depends_on': spec['depends_on'],
                     'computation_source_spec': spec}
                contract = {**carrier(173014), 'relationship_type': 'KNOWS',
                            'source_label': 'PERSON', 'destination_label': 'PERSON'}
                c = compile_terminal_edge_update(q, (root / spec['provenance']['file']).read_text(), contract)
                self.assertEqual(c['assignment_rows'], 173014)
                self.assertEqual(c['original_sha256'], spec['provenance']['sha256'])
                self.assertEqual(c['normalized_source_sha256'], spec['sha256'])

    def test_hash_and_declared_normalization_are_both_checked(self):
        for update, query in [(UPDATE + ' ', SOURCE), (UPDATE, SOURCE.replace('n+1', 'n+2'))]:
            with self.subTest(update=update, query=query), self.assertRaises(ValueError):
                compile_terminal_edge_update(source(query=query), update, carrier())

    def test_wrong_domain_or_uniqueness_rejected(self):
        for change in [{'unique_endpoints': False}, {'relationship_type': 'OTHER'},
                       {'source_label': 'OTHER'}, {'carrier_count': None}, {'statistics_sha256': None}]:
            with self.subTest(change=change), self.assertRaises(ValueError):
                compile_terminal_edge_update(source(), UPDATE, {**carrier(), **change})

    def test_unsupported_mutations_parameters_and_read_filters_rejected(self):
        examples = [UPDATE.replace('n+1', 'n+$x'), UPDATE.replace(' SET ', ' WHERE n>0 SET '),
                    UPDATE.replace(';', ', r.second=2;'), UPDATE.replace(' SET ', ' DELETE r SET '),
                    UPDATE.replace('OPTIONAL MATCH', 'MATCH'), UPDATE + ' RETURN 1;',
                    UPDATE.replace('n+1', 'r.score+1')]
        for query in examples:
            with self.subTest(query=query), self.assertRaises(ValueError):
                compile_terminal_edge_update(source(update=query), query, carrier())

    def test_carrier_multiplicity_and_shadowed_identity_rejected(self):
        examples = [UPDATE.replace('count(o) AS n', 'o.id AS n'),
                    UPDATE.replace('count(o) AS n', 'count(o) AS n, o.id AS extra'),
                    UPDATE.replace('count(o) AS n', 'count(o)+(1) AS n'),
                    UPDATE.replace('count(o) AS n', 'count(o) AS a'),
                    UPDATE.replace('WITH a,b,r,', 'WITH a,b,')]
        for query in examples:
            with self.subTest(query=query), self.assertRaises(ValueError):
                compile_terminal_edge_update(source(update=query), query, carrier())

    def test_zero_edge_domain_remains_valid(self):
        self.assertEqual(compile_terminal_edge_update(source(), UPDATE, carrier(0))['assignment_rows'], 0)


class CompleteOnlineCostTests(unittest.TestCase):
    def setUp(self):
        self.c = compile_terminal_edge_update(source(), UPDATE, carrier())
        self.m = model()

    def estimate(self, **kwargs):
        return estimate_online_producer(self.c, read(self.c), self.m, lookup_assumption=lookup(), **kwargs)

    def test_writes_use_complete_domain_not_underestimated_source_rows(self):
        p = self.estimate()
        self.assertEqual(p['read_estimated_rows'], '1')
        self.assertEqual(p['assignment_rows'], 4)
        self.assertEqual(p['terms']['scalar_write']['count'], '4')
        self.assertEqual(p['terms']['reverse_adjacency_probe']['count'], '12')
        self.assertEqual(p['work'], '135')
        self.assertIsNone(p['runtime_bound'])

    def test_normalized_complete_source_charges_endpoint_recovery(self):
        p = estimate_online_producer(self.c, read(self.c, normalized=True), self.m, lookup_assumption=lookup())
        self.assertEqual(p['terms']['endpoint_carrier_probe']['work'], '8')
        self.assertEqual(p['work'], '143')

    def test_rewritten_complete_source_keeps_all_candidate_dependencies(self):
        evidence = {**read(self.c), 'cypher_sha256': sha('complete rewritten source')}
        proof = {'scope': 'complete_normalized_source_rewrite',
                 'source_basis_sha256': self.c['normalized_source_sha256'],
                 'rewritten_cypher_sha256': evidence['cypher_sha256'],
                 'semantic_proof': 'rule_checked_under_declared_contracts', 'requires': ['first', 'second']}
        p = estimate_online_producer(self.c, evidence, self.m, lookup_assumption=lookup(), computation_contract=proof)
        self.assertEqual(p['computation_contract']['requires'], ['first', 'second'])
        self.assertEqual(p['work'], '143')
        with self.assertRaises(ValueError):
            estimate_online_producer(self.c, evidence, self.m, lookup_assumption=lookup(),
                                     computation_contract={**proof, 'scope': 'local_querypart'})

    def test_baseline_and_materialized_replacement_are_complete_requests(self):
        p = self.estimate()
        consumer = {'cypher_sha256': sha('complete consumer'), 'scope': 'complete_consumer',
                    'cost_unit': self.m['cost_unit'], 'work': 10}
        baseline = estimate_complete_request(consumer, [p], self.m, expected_source_ids=[p['source_id']])
        replacement = estimate_complete_request(consumer, [], self.m, expected_source_ids=[])
        self.assertEqual(baseline['work'], '146')
        self.assertEqual(replacement['work'], '11')
        self.assertNotIn('build_work', baseline)
        self.assertIsNone(baseline['runtime_bound'])
        with self.assertRaises(ValueError):
            estimate_complete_request(consumer, [], self.m, expected_source_ids=[p['source_id']])
        with self.assertRaises(ValueError):
            estimate_complete_request(consumer, [p, p], self.m, expected_source_ids=[p['source_id']])

    def test_missing_cost_lookup_or_transaction_semantics_rejected(self):
        bad_models = [model(), model(), model(), model()]
        del bad_models[0]['coefficients']['handoff']
        bad_models[1]['request_contract']['transaction_mode'] = 'unspecified'
        bad_models[2]['coefficients']['scalar_write'] = 0
        bad_models[3]['request_contract']['scope'] = 'consumer_only'
        for m in bad_models:
            with self.subTest(model=m), self.assertRaises(ValueError):
                estimate_online_producer(self.c, read(self.c), m, lookup_assumption=lookup())
        for k, v in [('basis', ''), ('reverse_probes_per_assignment', None), ('commits_per_producer', 0)]:
            with self.subTest(field=k), self.assertRaises(ValueError):
                estimate_online_producer(self.c, read(self.c), self.m, lookup_assumption={**lookup(), k: v})

    def test_mixed_units_wrong_query_or_model_rejected(self):
        for change in [{'cost_unit': 'milliseconds'}, {'cypher_sha256': sha('another')}, {'work': None}]:
            with self.subTest(change=change), self.assertRaises(ValueError):
                estimate_online_producer(self.c, {**read(self.c), **change}, self.m, lookup_assumption=lookup())
        p = self.estimate()
        m = copy.deepcopy(self.m)
        m['coefficients']['handoff'] = 99
        with self.assertRaises(ValueError):
            estimate_complete_request({'cypher_sha256': sha('q'), 'scope': 'complete_consumer',
                                       'cost_unit': m['cost_unit'], 'work': 1}, [p], m,
                                      expected_source_ids=[p['source_id']])

    def test_empty_carrier_still_has_explicit_dispatch_commit_and_handoff(self):
        c = compile_terminal_edge_update(source(), UPDATE, carrier(0))
        p = estimate_online_producer(c, read(c, work=0, rows=0), self.m, lookup_assumption=lookup())
        self.assertEqual(p['terms']['scalar_write']['work'], '0')
        self.assertEqual(p['work'], '3')


if __name__ == '__main__':
    unittest.main()
