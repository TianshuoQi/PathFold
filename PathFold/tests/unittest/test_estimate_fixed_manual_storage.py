"""Fixed original deployment storage and dependency tests without a database."""
import copy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import yaml

from myscripts import estimate_fixed_manual_storage as m
from myscripts.manual_index_catalog import make_catalog
from tests.unittest.test_estimate_bi_index_costs import SCHEMA, STATS, node, plan


def fixture():
    def unit(cid, target, props, ddl, source, deps=()):
        return {'id': cid, 'table': target, 'properties': props,
                'schema_statements': ddl, 'build_statement': source,
                'build_dependencies': list(deps), 'definition_sha256': cid}
    return {'candidates': [
        unit('summary', 'PERSON', ['summary'],
             ['ALTER TABLE PERSON ADD IF NOT EXISTS summary INT64 DEFAULT 0'],
             'FILL PERSON(summary) FROM (MATCH(p:PERSON)-[:PAIR]->(q:PERSON) RETURN p.id,count(q))', ['pair']),
        unit('pair', 'PAIR', [],
             ['CREATE REL TABLE IF NOT EXISTS PAIR(FROM PERSON TO PERSON)'],
             'FILL PAIR() FROM (MATCH(p:PERSON)-[:KNOWS]->(q:PERSON) RETURN DISTINCT p.id,q.id)'),
        unit('shared', 'KNOWS', ['a', 'b'],
             ['ALTER TABLE KNOWS ADD IF NOT EXISTS a INT64 DEFAULT 0',
              'ALTER TABLE KNOWS ADD IF NOT EXISTS b DOUBLE DEFAULT 1.0'],
             'FILL KNOWS(a,b) FROM (MATCH(p:PERSON)-[:KNOWS]->(q:PERSON) RETURN p.id,q.id,2,3.0)')],
        'source_files': {'fixture.cypher': 'fixture'}}


class FixedOriginalStorageTest(unittest.TestCase):
    def test_recursive_empty_batch_recognition_is_independent_of_candidate_names(self):
        source = 'MATCH (a:A)-[:R*0..]->(b:B) RETURN DISTINCT a.id,b.id'
        tree = node('DISTINCT', 2, node('PROJECTION', 2, node('GET_V', 2,
            node('RECURSIVE_EXTEND', 2, node('SCAN_NODE_TABLE', 2)))))
        record = plan(tree, [('a.id', 'INT64'), ('b.id', 'INT64')])
        spec = {'kind': 'derived_edge', 'columns': [], 'source_query': source, 'key_domains': [['A'], ['B']]}
        stats = {'selection_statistics': {'properties': {label: {'id': {'source': 'declared_primary_key'}} for label in ('A', 'B')}}}
        self.assertTrue(m.exact_recursive_empty_batch(spec, record, stats))
        spec['source_query'] = source.replace(' RETURN', ' WHERE a.id>10 RETURN')
        self.assertFalse(m.exact_recursive_empty_batch(spec, record, stats))

    def run_fixture(self, failed=None):
        catalog, observed = fixture(), []

        def fake_probe(probe, job, directory, stem, timeout, reuse):
            statistics = json.loads(Path(job['stats_path']).read_text())
            observed.append((copy.deepcopy(job), statistics))
            output = []
            for query in job['queries']:
                cid = query['id']
                if cid == failed:
                    output.append({'id': cid, 'ok': False, 'error': 'unknown source cardinality'})
                    continue
                count = 4 if cid == 'shared' else 2
                item = plan(node('PROJECTION', 500, node('SCAN_NODE_TABLE', 500)),
                            [(str(i), 'INT64') for i in range(count)])
                item['id'] = cid
                output.append(item)
            return {'complete': True, 'queries': output}

        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            schema, stats = directory / 'schema.yaml', directory / 'statistics.json'
            schema.write_text(yaml.safe_dump(SCHEMA))
            stats.write_text(json.dumps(STATS))
            with patch.object(m, 'run_probe', side_effect=fake_probe):
                report = m.estimate_fixed(catalog, schema, stats, 'unused', directory,
                                         budgets=[0, 5229, 5230, 9999])
            self.assertEqual(yaml.safe_load(schema.read_text()), SCHEMA)
            self.assertEqual(json.loads(stats.read_text()), STATS)
            self.assertEqual(json.loads((directory / 'fixed-original-manual-storage.json').read_text()), report)
        return report, observed

    def test_full_set_shared_columns_and_dependency_estimates(self):
        report, observed = self.run_fixture()
        self.assertEqual(report['status'], 'estimated')
        self.assertEqual(report['fixed_candidate_ids'], ['pair', 'shared', 'summary'])
        self.assertEqual(report['fixed_set_estimated_bytes'], 5230)
        self.assertEqual(report['storage']['pair']['estimated_bytes'], 4800)
        self.assertEqual(report['storage']['shared']['estimated_bytes'], 340)
        self.assertEqual(report['storage']['summary']['estimated_bytes'], 90)
        self.assertEqual(report['storage']['shared']['value_columns'], ['a', 'b'])
        self.assertEqual(report['storage']['shared']['row_width_assumptions']['dense_presence_bytes'], 0)
        self.assertEqual([[q['id'] for q in job['queries']] for job, _ in observed], [['pair', 'shared'], ['summary']])
        pair_stats = next(e for e in observed[1][1]['edge_type_statistics'] if e['type_name'] == 'PAIR')
        self.assertEqual(pair_stats['vertex_type_pair_statistics'][0]['count'], 100)
        self.assertEqual([b['status'] for b in report['budgets']], ['infeasible', 'infeasible', 'feasible', 'feasible'])
        self.assertIsNone(report['budgets'][0]['selected_ids'])
        self.assertEqual(report['budgets'][2]['selected_ids'], report['budgets'][3]['selected_ids'])
        self.assertFalse(report['automatic_candidates_read'])
        self.assertFalse(report['manual_subset_optimized'])

    def test_failed_dependency_stays_unknown_instead_of_zero_or_subset(self):
        report, observed = self.run_fixture(failed='pair')
        self.assertEqual(report['status'], 'needs_storage_data')
        self.assertIsNone(report['fixed_set_estimated_bytes'])
        self.assertEqual(set(report['storage']), {'shared'})
        self.assertEqual(set(report['unknown_storage']), {'pair', 'summary'})
        self.assertEqual(report['fixed_candidate_count'], 3)
        self.assertEqual(len(observed), 1)
        self.assertTrue(all(b['status'] == 'unknown' for b in report['budgets']))

    def test_runtime_parameters_and_overlapping_storage_are_rejected(self):
        catalog = fixture()
        catalog['candidates'][1]['build_statement'] = catalog['candidates'][1]['build_statement'].replace('p.id,q.id', 'p.id,$runtime')
        with self.assertRaisesRegex(ValueError, 'parameter-independent'):
            m.prepare_catalog(catalog, SCHEMA)
        catalog = fixture()
        duplicate = copy.deepcopy(catalog['candidates'][-1])
        duplicate['id'] = 'duplicate'
        catalog['candidates'].append(duplicate)
        with self.assertRaisesRegex(ValueError, 'overlap physical'):
            m.prepare_catalog(catalog, SCHEMA)

    def test_existing_fields_are_not_silently_charged_as_new(self):
        schema = copy.deepcopy(SCHEMA)
        schema['schema']['vertex_types'][0]['properties'] = [
            {'property_name': 'summary', 'property_id': 0, 'property_type': {'primitive_type': 'DT_SIGNED_INT64'}}]
        with self.assertRaisesRegex(ValueError, 'already exists'):
            m.prepare_catalog(fixture(), schema)

    def test_undeclared_dependency_and_changed_original_file_are_rejected(self):
        catalog = fixture()
        catalog['candidates'][0]['build_dependencies'] = []
        with self.assertRaisesRegex(ValueError, 'undeclared materialization dependencies'):
            m.prepare_catalog(catalog, SCHEMA)
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / 'index.cypher'
            source.write_text('original')
            catalog = {'template_root': tmp, 'source_files': {
                'index.cypher': hashlib.sha256(source.read_bytes()).hexdigest()}}
            self.assertEqual(m.verify_catalog_sources(catalog)['files_verified'], 1)
            source.write_text('changed')
            with self.assertRaisesRegex(ValueError, 'fingerprint changed'):
                m.verify_catalog_sources(catalog)

    def test_bag_sources_do_not_receive_a_distinct_key_cap(self):
        catalog = fixture()
        catalog['candidates'][1]['build_statement'] = catalog['candidates'][1]['build_statement'].replace('RETURN DISTINCT', 'RETURN')
        _, specs, _ = m.prepare_catalog(catalog, SCHEMA)
        size = m.storage_estimate(specs['pair'], 500, STATS)
        self.assertFalse(size['group_domain_cap_applied'])
        self.assertEqual(size['storage_records'], 500)
        self.assertEqual(size['estimated_bytes'], 24000)
        self.assertFalse(m.unique_projected_keys('MATCH(p:PERSON) RETURN p.id, SUM(p.id) + length(p.name)', 1))
        self.assertTrue(m.unique_projected_keys('MATCH(p:PERSON) RETURN p.id, SUM(CASE p.id WHEN 1 THEN 2 ELSE 0 END)', 1))

    def test_original_catalog_keeps_all_seventeen_including_weight_sources(self):
        root = Path(__file__).resolve().parents[2]
        schema = yaml.safe_load((root / 'tests/resources/ldbc/configs/graph-bi.yaml').read_text())
        catalog = make_catalog()
        prepared, specs, order = m.prepare_catalog(catalog, schema)
        self.assertEqual(len(specs), 17)
        self.assertEqual(set(specs), {row['id'] for row in catalog['candidates']})
        for cid in ('M-knows_bi15_weight', 'M-knows_bi19_weight', 'M-knows_bi20_weight'):
            self.assertIn(cid, specs)
            self.assertEqual(specs[cid]['kind'], 'edge')
        self.assertLess(order.index('M-root_post'), order.index('M-root_forum'))
        self.assertEqual(len(specs['M-knows_reply_fwd']['columns']), 3)
        self.assertEqual(len(specs['M-knows_like_fwd']['columns']), 2)
        self.assertEqual(specs['M-knows_bi15_weight']['columns'][0]['default'], '1.0')
        self.assertEqual(specs['M-knows_bi19_weight']['columns'][0]['default'], '10000000000000.0')
        self.assertNotEqual(prepared, schema)


if __name__ == '__main__':
    unittest.main()
