"""Comparison of exported index values (unit checks; no engine run)."""
import unittest

from myscripts import validate_manual_candidate_values as validate
from myscripts.measure_index_pipeline import Unqualified


def exported(rows, types=None):
    return {'ok': True, 'rows': rows, 'types': types or [7, 1, 1],
            'samples': [{'ok': True, 'row_count': len(rows), 'result_sha256': 'a' * 64, 'schema_sha256': 'b' * 64}]}


def recipe():
    return {'keys': [{'labels': ['COMMENT', 'POST']}],
            'columns': [{'manual_column': 'count', 'automatic_column_index': 0,
                         'manual_default_value': 0, 'manual_default_cypher': '0'}],
            'carrier': {'kind': 'vertex'}}


class MaterializedValueUnitTests(unittest.TestCase):
    def compare(self, left, right, **kwargs):
        return validate.compare_exports(exported(left), exported(right), recipe(),
            manual_source_rows=kwargs.get('manual_source_rows', 1), automatic_source_rows=1)

    def test_typed_graph_keys_keep_overlapping_numeric_ids_distinct(self):
        left = [['COMMENT', 10, 2], ['POST', 10, 5]]
        self.assertEqual(self.compare(left, list(reversed(left)))['status'], 'passed')
        result = self.compare(left, [['COMMENT', 10, 5], ['POST', 10, 2]])
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(result['missing_rows'], 2)

    def test_parallel_key_multiplicity_is_not_hidden_by_set_comparison(self):
        rows = [['POST', 10, 2], ['POST', 10, 2]]
        result = self.compare(rows, rows)
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(result['manual_duplicate_typed_keys'], 1)

    def test_empty_sources_and_default_only_results_cannot_supply_nonempty_evidence(self):
        self.assertEqual(self.compare([['POST', 1, 0]], [['POST', 1, 0]], manual_source_rows=0)['status'], 'unknown')
        self.assertEqual(self.compare([], [])['status'], 'unknown')
        self.assertEqual(self.compare([['POST', 1, 0]], [['POST', 1, 0]])['status'], 'failed')

    def test_present_null_is_distinct_from_default_zero_and_type_change(self):
        self.assertEqual(self.compare([['POST', 1, None]], [['POST', 1, 0]])['status'], 'failed')
        result = validate.compare_exports(exported([['POST', 1, 1]], [7, 1, 1]),
            exported([['POST', 1, 1]], [7, 1, 5]), recipe(), manual_source_rows=1, automatic_source_rows=1)
        self.assertFalse(result['result_types_equal'])
        self.assertEqual(result['status'], 'failed')

    def test_export_falls_back_only_for_absent_group_not_stored_null(self):
        query = validate.export_query({'table': 'COMMENT'}, recipe(), branches=[
            {'value_columns': ['iv_value'], 'presence_column': 'iv_present', 'target': 'COMMENT'}])
        self.assertIn('CASE WHEN a.`iv_present` = true THEN a.`iv_value` ELSE 0 END', query)
        self.assertNotIn('COALESCE', query.upper())
        self.assertIn('label(a) AS key_0_label', query)

    def test_truncated_export_is_not_a_value_comparison(self):
        row = exported([['POST', 1, 4]])
        row['rows'] = []
        with self.assertRaises(Unqualified):
            validate.compare_exports(row, exported([['POST', 1, 4]]), recipe(),
                                     manual_source_rows=1, automatic_source_rows=1)

    def test_equal_rows_without_type_schema_remain_unknown(self):
        left = exported([['POST', 1, 4]])
        right = exported([['POST', 1, 4]])
        left.pop('types')
        right.pop('types')
        result = validate.compare_exports(left, right, recipe(), manual_source_rows=1, automatic_source_rows=1)
        self.assertEqual(result['status'], 'unknown')



if __name__ == '__main__':
    unittest.main()
