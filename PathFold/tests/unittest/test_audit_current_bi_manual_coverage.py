"""The current manual oracle includes FILL, aggregate SET and date definitions."""
from pathlib import Path
import unittest

import yaml

from myscripts.audit_current_bi_manual_coverage import current_catalog


ROOT = Path(__file__).resolve().parents[2]
SCHEMA = yaml.safe_load((ROOT / 'tests/resources/ldbc/configs/graph-bi.yaml').read_text())


class CurrentManualInventoryTests(unittest.TestCase):
    def test_all_current_definitions_and_bag_root_are_independent_oracle_units(self):
        inventory = current_catalog(SCHEMA)
        self.assertEqual(inventory['index_fill_statements'], 32)
        self.assertEqual(len(inventory['candidates']), 33)
        self.assertEqual(len(inventory['deduplicated_units']), 21)
        self.assertFalse(inventory['manual_files_used_for_generation'])
        roots = [unit for unit in inventory['candidates'] if unit['table'] == 'ROOT_POST']
        bag = next(unit for unit in roots if unit['owners'] == ['bi15a'])
        distinct = next(unit for unit in roots if 'DISTINCT' in unit['build_statement'])
        for members in inventory['deduplicated_units']:
            self.assertFalse(bag['id'] in members and distinct['id'] in members)
        weight = next(unit for unit in inventory['candidates']
                      if unit['owners'] == ['bi15a'] and unit['table'] == 'KNOWS')
        self.assertIn(bag['id'], weight['build_dependencies'])
        rank = [unit for unit in inventory['candidates'] if unit['origin_kind'] == 'SET_precomputation']
        self.assertEqual(len(rank), 1)
        self.assertEqual(rank[0]['properties'], ['bi4MaxCountryMemberCount'])
        self.assertNotIn(' SET ', rank[0]['build_statement'])
        self.assertIn('max(numberOfMembers)', rank[0]['build_statement'])

    def test_midnight_parameter_oracle_requires_an_explicit_valid_date(self):
        inventory = current_catalog(SCHEMA, end_dates=['2011-05-19'])
        self.assertEqual(len(inventory['deduplicated_units']), 22)
        dates = [unit for unit in inventory['candidates'] if unit['origin_kind'] == 'parameter_Fill']
        self.assertEqual(len(dates), 1)
        self.assertEqual(dates[0]['parameter_contract'], {'endDate': '2011-05-19 00:00:00'})
        self.assertIn("TIMESTAMP('2011-05-19 00:00:00')", dates[0]['build_statement'])
        for invalid in ['2011-05-19T16:59:55', '2011-02-30', '20110519']:
            with self.assertRaises(ValueError):
                current_catalog(SCHEMA, end_dates=[invalid])


if __name__ == '__main__':
    unittest.main()
