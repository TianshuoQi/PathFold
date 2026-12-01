"""Actual-catalog and resume contracts, using plain records and temporary files."""
import copy
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from selection import hetionet_implicit_campaign as campaign


class ImplicitCampaignContractTests(unittest.TestCase):
    def setUp(self):
        self.targets = {'I-example-native': [
            {'table': 'Gene', 'columns': ['iv_example_v0', 'iv_example_present']}]}
        self.row = {
            'plan_capture_ok': True,
            'plan_source': 'opened_database_catalog',
            'NEUG_DISABLE_INDEX_REWRITE': '0',
            'NEUG_INDEX_REWRITE_ALLOW_TARGETS': None,
            'logical_plan': 'AGGREGATE[SUM(g.iv_example_v0)]\nSCAN_NODE_TABLE[g:Gene]',
            'ready_fill_indexes': [{'name': 'fill-example', 'table': 'Gene',
                'state': 'READY', 'target_columns': ['iv_example_v0', 'iv_example_present']}],
        }

    def test_public_targets_allow_only_engine_private_maintenance_columns(self):
        row = copy.deepcopy(self.row)
        row['ready_fill_indexes'][0]['target_columns'].append('__neug_fill_state_n_rows_example')
        checked = campaign.verify_plan(row, self.targets, implicit=True)
        self.assertEqual(checked['plan_mentions_selected_candidates'], ['I-example-native'])
        self.assertEqual(checked['ready_fill_index_count'], 1)
        row['ready_fill_indexes'][0]['target_columns'].append('iv_other_public_value')
        with self.assertRaisesRegex(ValueError, 'unselected READY'):
            campaign.verify_plan(row, self.targets, implicit=True)

    def test_extra_unbudgeted_ready_index_is_rejected_even_on_the_same_table(self):
        for table in ('Gene', 'IVF_unselected_relation'):
            with self.subTest(table=table):
                row = copy.deepcopy(self.row)
                row['ready_fill_indexes'].append({'name': 'unbudgeted', 'table': table,
                    'state': 'READY', 'target_columns': ['iv_unbudgeted_v0']})
                with self.assertRaisesRegex(ValueError, 'unselected READY'):
                    campaign.verify_plan(row, self.targets, implicit=True)

    def test_every_selected_target_must_be_present_and_ready(self):
        for modification in ('absent', 'missing-column', 'building'):
            with self.subTest(modification=modification):
                row = copy.deepcopy(self.row)
                if modification == 'absent':
                    row['ready_fill_indexes'] = []
                elif modification == 'missing-column':
                    row['ready_fill_indexes'][0]['target_columns'].remove('iv_example_v0')
                else:
                    row['ready_fill_indexes'][0]['state'] = 'BUILDING'
                with self.assertRaisesRegex(ValueError, 'Selected physical targets missing'):
                    campaign.verify_plan(row, self.targets, implicit=True)

    def test_rewrite_environment_must_match_the_measurement_mode(self):
        for setting in ('1', None):
            with self.subTest(setting=setting):
                row = {**self.row, 'NEUG_DISABLE_INDEX_REWRITE': setting}
                with self.assertRaisesRegex(ValueError, 'rewrite environment'):
                    campaign.verify_plan(row, self.targets, implicit=True)
        row = {**self.row, 'NEUG_INDEX_REWRITE_ALLOW_TARGETS': 'Gene.iv_example_v0'}
        with self.assertRaisesRegex(ValueError, 'target allowlist'):
            campaign.verify_plan(row, self.targets, implicit=True)
        baseline = {**self.row, 'ready_fill_indexes': []}
        with self.assertRaisesRegex(ValueError, 'rewrite environment'):
            campaign.verify_plan(baseline, {}, implicit=False)
        baseline['NEUG_DISABLE_INDEX_REWRITE'] = '1'
        self.assertEqual(campaign.verify_plan(baseline, {}, implicit=False)
                         ['ready_fill_index_count'], 0)

    def test_baseline_cannot_obtain_free_ready_indexes(self):
        row = {**self.row, 'NEUG_DISABLE_INDEX_REWRITE': '1'}
        with self.assertRaisesRegex(ValueError, 'Index-free baseline'):
            campaign.verify_plan(row, {}, implicit=False)

    def test_completed_deployment_reuse_refuses_a_changed_database_snapshot(self):
        # This is an ordinary directory containing one text file, never a DB.
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary) / 'configuration'
            database = folder / 'database'
            database.mkdir(parents=True)
            state_file = database / 'materialized-state'
            state_file.write_text('original')
            builds = {'I-example-native': {'commands': ['unused fake build']}}
            selected = ['I-example-native']
            guard = SimpleNamespace(digest='frozen-engine')
            campaign.save(folder / 'selected.json', {'selected': selected,
                'engine_digest': guard.digest, 'builds_sha256': campaign.digest(builds)})
            complete = {'selected': selected, 'storage_bytes': 8192,
                        'database_snapshot': campaign.database_snapshot(database)}
            campaign.save(folder / 'build-complete.json', complete)
            with patch.object(campaign, 'clone_owned_database') as clone, \
                    patch.object(campaign, 'materialize_native') as materialize:
                reused, record = campaign.deploy({}, Path(temporary) / 'unused-base', builds,
                    selected, folder, 16384, guard)
                self.assertEqual(reused, database)
                self.assertEqual(record['storage_bytes'], 8192)
                state_file.write_text('changed materialization after checkpoint')
                with self.assertRaisesRegex(ValueError, 'Owned deployment changed'):
                    campaign.deploy({}, Path(temporary) / 'unused-base', builds,
                        selected, folder, 16384, guard)
                clone.assert_not_called()
                materialize.assert_not_called()


if __name__ == '__main__':
    unittest.main()
