"""Pure full-domain native-weight qualification checks; no database."""
import copy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from myscripts import audit_frozen_automatic_weights as audit
from myscripts.measure_index_runtime import fingerprint


ORIGINAL = 'MATCH(a:STOP)-[r:LINK]->(b:STOP) SET r.score=2.0'
SOURCE_HASH = hashlib.sha256(b'original normalized source').hexdigest()


def substitution():
    return {'source_id': 'compute-weight', 'candidate_id': 'C', 'source_sha256': SOURCE_HASH,
            'property': 'score', 'replacement_property': 'iv_weight', 'presence_property': 'iv_present',
            'producer_execution': 'eliminated_by_complete_materialization',
            'domain': {'relationship_type': 'LINK', 'typed_endpoint_pairs': [['STOP', 'STOP']],
                       'total_carrier_domain': True, 'unique_endpoints': True}}


def policy():
    original_hash = hashlib.sha256(ORIGINAL.encode()).hexdigest()
    request = {'id': 'request-a', 'shared_query_id': 'route', 'baseline': {'online_commands': [ORIGINAL],
               'evidence': {'original_sha256': {'compute-weight': original_hash}}},
               'selected': {'online_commands': [], 'requires': ['C'],
                            'evidence': {'static_proof': {'producer_substitutions': [substitution()]}}}}
    second = copy.deepcopy(request)
    second['id'] = 'request-b'
    return {'selected': ['C'], 'build_order': ['C'], 'builds': {'C': {'commands': ['FILL LINK(iv_weight) FROM (RETURN 1)']}},
            'selected_schema_commands': [], 'requests': [request, second]}


def raw(rows, *, selected=False):
    return {'complete': True, 'process_status': 0, 'queries': [{
        'id': 'values', 'ok': True, 'rows': rows,
        'columns': ['sourceId', 'targetId', 'weight'] + (['present'] if selected else []),
        'types': [3, 3, 6] + ([8] if selected else []),
        'samples': [{'ok': True, 'phase': 'timed', 'row_count': len(rows),
                     'result_sha256': 'frozen-result', 'schema_sha256': 'frozen-schema'}]}]}


class AutomaticWeightAuditTests(unittest.TestCase):
    def certificate(self, root):
        p = policy()
        required = audit.required_substitutions(p)
        deployment = {'snapshot': [['schema', 123, 456]], 'sandbox': str(root / 'selected-db')}
        files = {}
        for name in ('reference-report', 'reference-export', 'selected-input', 'selected-output'):
            path = root / (name + '.json')
            path.write_text(json.dumps({'artifact': name}))
            files[name] = path
        comparison = audit.compare_native_rows(raw([[1, 2, 2.0]]), raw([[1, 2, 2.0, True]], selected=True), 1)
        report = {'format': 'frozen_automatic_weight_audit_v1', 'status': 'passed',
            'source_unchanged': True, 'engine_unchanged': True, 'selected_unchanged': True,
            'full_domain_weight_and_presence_qualified': True, 'source_fingerprint': 'source', 'engine': 'engine',
            'policy_sha256': fingerprint(p), 'build_contract_sha256': fingerprint(audit.build_contract(p)),
            'selected_snapshot_sha256': fingerprint(deployment['snapshot']), 'sandbox': deployment['sandbox'],
            'required_substitutions': required, 'original_reference_report': str(files['reference-report']),
            'original_reference_report_sha256': audit.file_hash(files['reference-report']),
            'audits': [{'substitution': required[0], 'comparison': comparison,
                'reference': {'files': {str(files['reference-export']): audit.file_hash(files['reference-export'])}},
                'selected_export_input': str(files['selected-input']),
                'selected_export_input_sha256': audit.file_hash(files['selected-input']),
                'selected_export_output': str(files['selected-output']),
                'selected_export_output_sha256': audit.file_hash(files['selected-output'])}]}
        path = root / 'report.json'
        path.write_text(json.dumps(report))
        return p, deployment, path, report, files

    def test_gate_returns_shared_ids_only_after_exact_deployment_and_artifact_validation(self):
        with tempfile.TemporaryDirectory() as temporary:
            p, deployment, path, _, _ = self.certificate(Path(temporary))
            qualified = audit.validate_frozen_weight_qualification(path, p, deployment, 'engine', 'source')
            self.assertEqual(qualified, {'route'})

    def test_gate_rejects_other_build_snapshot_or_changed_export(self):
        with tempfile.TemporaryDirectory() as temporary:
            p, deployment, path, _, files = self.certificate(Path(temporary))
            wrong = copy.deepcopy(deployment); wrong['snapshot'][0][1] = 987
            with self.assertRaisesRegex(ValueError, 'does not match'):
                audit.validate_frozen_weight_qualification(path, p, wrong, 'engine', 'source')
            files['selected-output'].write_text('changed')
            with self.assertRaisesRegex(ValueError, 'export artifact changed'):
                audit.validate_frozen_weight_qualification(path, p, deployment, 'engine', 'source')

    def test_gate_never_accepts_boolean_pass_without_full_field_inventory(self):
        with tempfile.TemporaryDirectory() as temporary:
            p, deployment, path, report, _ = self.certificate(Path(temporary))
            report['audits'] = []
            path.write_text(json.dumps(report))
            with self.assertRaisesRegex(ValueError, 'omits or duplicates'):
                audit.validate_frozen_weight_qualification(path, p, deployment, 'engine', 'source')

    def test_parameter_instances_require_one_export_per_physical_source(self):
        required = audit.required_substitutions(policy())
        self.assertEqual(len(required), 1)
        self.assertEqual(required[0]['original_update_sha256'], hashlib.sha256(ORIGINAL.encode()).hexdigest())

    def test_producer_free_request_without_current_proof_cannot_bypass_audit(self):
        p = policy()
        p['requests'][0]['selected']['evidence'] = {}
        with self.assertRaisesRegex(ValueError, 'lacks its automatic'):
            audit.required_substitutions(p)

    def test_partial_or_baseline_request_does_not_claim_source_elimination(self):
        p = policy()
        for request in p['requests']:
            request['selected']['online_commands'] = [ORIGINAL]
        self.assertEqual(audit.required_substitutions(p), [])

    def test_hash_or_selected_membership_drift_is_rejected(self):
        for change in ('hash', 'selected'):
            p = policy()
            if change == 'hash':
                p['requests'][0]['baseline']['online_commands'] = ['different SET']
            else:
                p['selected'] = []
            with self.subTest(change=change), self.assertRaises(ValueError):
                audit.required_substitutions(p)

    def test_export_has_complete_typed_domain_value_and_presence(self):
        schema = {'schema': {'vertex_types': [{'type_name': 'STOP', 'primary_keys': ['id']}]}}
        query = audit.export_query(substitution(), schema)
        self.assertIn('MATCH(a:`STOP`)-[r:`LINK`]->(b:`STOP`)', query)
        self.assertIn('r.`iv_weight` AS weight,r.`iv_present` AS present', query)
        self.assertNotIn('WHERE', query)
        self.assertNotIn('SET', query)

    def test_full_value_equality_and_presence_pass(self):
        comparison = audit.compare_native_rows(raw([[1, 2, 2.0], [2, 3, 1e13]]),
            raw([[2, 3, 1e13, True], [1, 2, 2.0, True]], selected=True), 2)
        self.assertEqual(comparison['status'], 'passed')
        self.assertEqual(comparison['mismatched_values'], 0)
        self.assertEqual(comparison['reference_weights_sha256'], comparison['selected_weights_sha256'])

    def test_equal_weight_with_absent_materialization_still_fails(self):
        with self.assertRaisesRegex(ValueError, 'absent'):
            audit.compare_native_rows(raw([[1, 2, 2.0]]), raw([[1, 2, 2.0, False]], selected=True), 1)

    def test_wrong_values_or_endpoint_inventory_are_reported(self):
        actual = audit.compare_native_rows(raw([[1, 2, 2.0], [2, 3, 3.0]]),
            raw([[1, 2, 9.0, True], [3, 2, 3.0, True]], selected=True), 2)
        self.assertEqual(actual['status'], 'failed')
        self.assertEqual(actual['mismatched_values'], 1)
        self.assertEqual(actual['missing_endpoints'], 1)
        self.assertEqual(actual['extra_endpoints'], 1)

    def test_incomplete_duplicate_and_wrong_type_exports_are_never_admitted(self):
        rows = raw([[1, 2, 2.0, True]], selected=True)
        examples = []
        unfinished = copy.deepcopy(rows); unfinished['complete'] = False; examples.append((unfinished, 1))
        wrong_type = copy.deepcopy(rows); wrong_type['queries'][0]['types'][3] = 3; examples.append((wrong_type, 1))
        examples.append((raw([[1, 2, 2.0, True], [1, 2, 2.0, True]], selected=True), 2))
        for actual, count in examples:
            reference = raw([[1, 2, 2.0]] if count == 1 else [[1, 2, 2.0], [2, 3, 3.0]])
            with self.subTest(actual=actual), self.assertRaises(ValueError):
                audit.compare_native_rows(reference, actual, count)
        with self.assertRaisesRegex(ValueError, 'carrier count differs'):
            audit.compare_native_rows(raw([[1, 2, 2.0]]), rows, 2)

    def test_reference_is_hash_matched_original_set_not_manual_output(self):
        required = audit.required_substitutions(policy())[0]
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            original_db = str(root / 'original-set-clone')
            values = [[1, 2, 2.0]]
            report = {'original_set_database': original_db, 'expected_edges': 1, 'pipelines': {'generic-source': {
                'status': 'passed', 'normalized_source_sha256': SOURCE_HASH,
                'original_update_sha256': required['original_update_sha256'],
                'comparisons': {'original_set_vs_normalized_source': {
                    'status': 'passed', 'original_sha256': fingerprint([(1, 2, '2.0')])}}}}}
            files = {'SET-input': {'commands': ['ALTER TABLE LINK ADD score DOUBLE', ORIGINAL], 'queries': [], 'database': original_db},
                     'SET-output': {'complete': True, 'queries': []},
                     'export-input': {'commands': [], 'database': original_db},
                     'export-output': raw(values)}
            for name, value in files.items():
                (root / ('generic-source-actual-original-' + name + '.json')).write_text(json.dumps(value))
            original, provenance = audit.load_original_reference(root, report, required)
            self.assertEqual(original['queries'][0]['rows'], values)
            self.assertEqual(len(provenance['files']), 4)
            report['pipelines']['generic-source']['original_update_sha256'] = 'manual-definition'
            with self.assertRaisesRegex(ValueError, 'No unique completed original SET reference'):
                audit.load_original_reference(root, report, required)


if __name__ == '__main__':
    unittest.main()
