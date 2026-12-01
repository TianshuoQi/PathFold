"""Baseline output contracts come from matching original metadata bindings."""
import copy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from selection.generate_rewrites import read_baseline_binding


class BaselineOutputContractTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name)
        self.schema = self.path / 'schema.yaml'
        self.schema.write_text('schema: fixture\n')
        self.query = {'id': 'example', 'cypher': 'MATCH(p:PERSON) WHERE p.id=$id RETURN p.id',
                      'parameter_types': {'id': 'INT64'}}
        self.enumeration = {'input': {'queries': [self.query]}}
        self.input = {'schema': str(self.schema), 'queries': [
            dict(self.query, id='baseline:example', wire_columns=True)]}
        self.output = {'complete': True, 'executes_queries': False, 'queries': [
            {'id': 'baseline:example', 'ok': True, 'cost': 999,
             'columns': [{'name': 'p.id', 'type': 'INT64'}],
             'wire_columns': [{'name': '_0_p.id', 'type': 'INT64'}],
             'wire_column_source': 'GResultSchema_alias_contract'}]}

    def manifest(self):
        ip, op, manifest = (self.path / name for name in ('input.json', 'output.json', 'manifest.json'))
        ip.write_text(json.dumps(self.input))
        op.write_text(json.dumps(self.output))
        manifest.write_text(json.dumps({'metadata_input': str(ip), 'metadata_output': str(op),
            'input_sha256': {str(p): hashlib.sha256(p.read_bytes()).hexdigest()
                             for p in (ip, op, self.schema)}}))
        return manifest

    def test_contract_keeps_typed_public_columns_and_input_but_no_cost(self):
        plans, evidence = read_baseline_binding(self.manifest(), self.enumeration, self.schema)
        plan = plans['baseline:example']
        self.assertEqual(plan['columns'], [{'name': '_0_p.id', 'type': 'INT64'}])
        self.assertEqual(plan['logical_columns'], [{'name': 'p.id', 'type': 'INT64'}])
        self.assertEqual(plan['column_namespace'], 'wire')
        self.assertEqual(plan['cypher'], self.query['cypher'])
        self.assertEqual(plan['parameter_types'], {'id': 'INT64'})
        self.assertEqual(plan['query_sha256'], hashlib.sha256(self.query['cypher'].encode()).hexdigest())
        self.assertNotIn('cost', plan)
        self.assertIs(evidence['executes_queries'], False)

    def test_absent_and_failed_bindings_leave_contract_unavailable(self):
        self.assertEqual(read_baseline_binding(None, self.enumeration), (None, None))
        for rows in ([], [{'id': 'baseline:example', 'ok': False, 'error': 'unsupported'}]):
            with self.subTest(rows=rows):
                self.output['queries'] = rows
                plans, _ = read_baseline_binding(self.manifest(), self.enumeration, self.schema)
                self.assertEqual(plans, {})

    def test_logical_display_names_are_not_a_public_output_contract(self):
        del self.output['queries'][0]['wire_columns']
        plans, _ = read_baseline_binding(self.manifest(), self.enumeration, self.schema)
        self.assertEqual(plans, {})

    def test_wire_names_require_the_matching_probe_mode_and_contract_source(self):
        original_input, original_output = copy.deepcopy(self.input), copy.deepcopy(self.output)
        for defect in ('probe_mode', 'source'):
            with self.subTest(defect=defect):
                self.input, self.output = copy.deepcopy(original_input), copy.deepcopy(original_output)
                if defect == 'probe_mode': self.input['queries'][0]['wire_columns'] = False
                else: self.output['queries'][0]['wire_column_source'] = 'logical_display_names'
                with self.assertRaisesRegex(ValueError, 'execution alias contract'):
                    read_baseline_binding(self.manifest(), self.enumeration, self.schema)

    def test_stale_query_parameter_types_or_untyped_columns_are_rejected(self):
        original_input, original_output = copy.deepcopy(self.input), copy.deepcopy(self.output)
        for defect in ('query', 'parameter', 'type', 'executed', 'duplicate'):
            with self.subTest(defect=defect):
                self.input, self.output = copy.deepcopy(original_input), copy.deepcopy(original_output)
                if defect == 'query': self.input['queries'][0]['cypher'] = 'RETURN 1'
                elif defect == 'parameter': self.input['queries'][0]['parameter_types']['id'] = 'STRING'
                elif defect == 'type': del self.output['queries'][0]['wire_columns'][0]['type']
                elif defect == 'executed': self.output['executes_queries'] = True
                else: self.output['queries'].append(copy.deepcopy(self.output['queries'][0]))
                with self.assertRaises(ValueError):
                    read_baseline_binding(self.manifest(), self.enumeration, self.schema)

    def test_changed_probe_output_and_schema_are_rejected(self):
        manifest = self.manifest()
        (self.path / 'output.json').write_text('{}')
        with self.assertRaisesRegex(ValueError, 'hash mismatch'):
            read_baseline_binding(manifest, self.enumeration, self.schema)
        manifest = self.manifest()
        self.schema.write_text('schema: changed\n')
        with self.assertRaisesRegex(ValueError, 'schema differs'):
            read_baseline_binding(manifest, self.enumeration, self.schema)


if __name__ == '__main__':
    unittest.main()
