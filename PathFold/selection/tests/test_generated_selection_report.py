"""Replay the report's artifact contract without a database or solver call."""
import copy
import json
from pathlib import Path
import tempfile
import unittest

from myscripts.index_cost_preparation import cost_job
from selection.generated_costs import batch_costs
from selection.generated_selection_report import Audit
from selection.lsqb_implicit_report import BUDGETS, LABELS, digest, sha
from selection.select import save


class GeneratedSelectionReportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.source, self.selection, self.root = (
            self.base / name for name in ('source', 'selection', 'validation'))
        engine = self.base / 'engine'
        engine.mkdir()
        (engine / 'libneug.so').write_bytes(b'fixture binary identity')
        save(engine / 'snapshot.json', {'files_sha256': {
            str(engine / 'libneug.so'): sha(engine / 'libneug.so')}})
        self.manifest = dict(engine_digest='estimate-engine', rewrite_costs_used_for_selection=False,
            historical_candidate_space_observations_used=False, source=str(self.source),
            source_sha256={str(engine / 'snapshot.json'): sha(engine / 'snapshot.json')},
            implementation_sha256={})
        save(self.selection / 'manifest.json', self.manifest)
        save(self.root / 'manifest.json', dict(selection_root=str(self.selection),
            source_sha256={}, implementation_sha256={}))
        self.problem = dict(candidates=[dict(id='i', size_bytes=5)],
            queries=[dict(id='q', frequency=1, baseline_cost=10,
                plans=[dict(id='p', requires=['i'], cost=10)])],
            execution_policy=dict(implicit_rewrite_is_validation_only=True), model_provenance={})
        save(self.selection / 'estimated/problem.json', self.problem)
        save(self.source / 'plans/native-enumeration.json', dict(candidates=[dict(id='i')],
            input=dict(queries=[dict(id='q', cypher='RETURN 1 AS n')])))
        fill = 'FILL Example FROM (MATCH(a:P) RETURN a)'
        save(self.source / 'plans/native-builds.json', {'i': dict(commands=[fill])})
        save(self.source / 'catalog/completed.json', dict(catalog_kind='hypothetical', physical_builds=0,
            storage={'i': dict(value=5, unit='bytes')}))
        save(self.source / 'plans/prepared.json', dict(jobs=[dict(id='generated', cypher='RETURN 1 AS n')],
            pending_plans=[dict(id='p', query_id='q', requires=['i'],
                evidence=dict(components=[dict(job_id='generated')]))]))
        jobs = [cost_job(dict(id=key, cypher='RETURN 1 AS n', wire_columns=True))
                for key in ('baseline:q', 'generated')]
        score = dict(model='execution-work-v2', unit='estimated_execution_work',
            stage='execution_preparation', supported=True, work=10)
        search = dict(compared=False, alternatives=0, failures=0, complete=True)
        raw = dict(complete=True, executes_queries=False, uses_fill_rewriter=False,
            implicit_rewrite_disabled=True, executes_fills=False, catalog_fills=[fill],
            registered_catalog_entries=['i'], queries=[dict(id=job['id'], ok=True,
                logical_plan_stage='execution_preparation', execution_cost=score,
                index_rewrite_search=search, wire_column_source='GResultSchema_alias_contract',
                wire_columns=[dict(name='n', type='INT64')]) for job in jobs])
        costs = batch_costs(jobs, raw, fills=[fill])
        batch = self.selection / 'estimated/batches/0000'
        request = dict(schema=str(self.source / 'catalog/schema.yaml'),
            stats_path=str(self.source / 'catalog/statistics.json'), catalog_fills=[fill], queries=jobs)
        save(batch / 'input.json', request)
        save(batch / 'result.json', raw)
        save(batch / 'costs.json', costs)
        save(batch / 'completed.json', dict(request_sha256=digest(request), engine_digest='estimate-engine',
            files_sha256={name: sha(batch / name) for name in ('result.json', 'costs.json')}))
        save(self.selection / 'estimated/costs.json', costs)
        save(self.selection / 'estimate-complete.json', dict(status='passed', priced_jobs=2,
            implicit_rewrite_searches=0))
        save(self.selection / 'selection-complete.json', dict(status='passed',
            implicit_rewrite_searches=0, rewrite_costs_used_for_selection=False))
        cfg = dict(runs=5, warmup=1, engine_digest='runtime-engine', query_timeout_seconds=30)
        save(self.root / 'experiment.json', cfg)
        save(self.root / 'workload.json', [dict(model_query_id='q', count=100000)])
        folder = self.root / 'baseline'
        snapshot = [['graph', 123, 456]]
        save(folder / 'database-snapshot.json', snapshot)
        signature = [1, 'typed-result', 'schema']
        samples = [dict(phase=phase, ok=True, elapsed_ms=time, row_count=1,
            result_sha256='typed-result', schema_sha256='schema') for phase, time in
            [('warmup', 900), ('timed', 1), ('timed', 2), ('timed', 3), ('timed', 4), ('timed', 5)]]
        observation = dict(model_query_id='q', columns=['n'], types=['INT64'], signature=signature,
            samples=samples, median_ms=3, execution_cost=score, index_rewrite_search=search,
            plan_mentions_selected_candidates=[])
        save(folder / 'validated.json', dict(status='passed', failures=[], implicit_rewrite=False,
            queries={'run-q': observation}))
        job = dict(queries=[dict(id='run-q', cypher='RETURN 1 AS n', ordered=False,
            capture_logical_plan=True)], commands=[], database=str(folder / 'database'), runs=5, warmup=1)
        save(folder / 'run-q-input.json', job)
        actual = dict(id='run-q', ok=True, plan_capture_ok=True, plan_source='opened_database_catalog',
            catalog_directory=str(folder / 'database'), NEUG_DISABLE_INDEX_REWRITE='1',
            ready_fill_indexes=[], columns=['n'], types=['INT64'], samples=samples,
            execution_cost=score, logical_plan_stage='execution_preparation', index_rewrite_search=search)
        runtime = dict(complete=True, process_status=0, batch_process_status=0, queries=[actual])
        save(folder / 'run-q-output.json', runtime)
        context = digest(dict(experiment=cfg, selected_targets={}, database_snapshot=snapshot,
            baseline_signatures=None))
        save(folder / 'run-q-checkpoint.json', dict(result=runtime,
            key=digest([job, 30, context, 'runtime-engine'], compact=True)))
        rows = []
        for budget in BUDGETS:
            for method in LABELS:
                directory = self.selection / 'decisions' / str(budget) / method
                decision = dict(selected=[], feasible=True, violations=[], size_bytes=0, objective=0,
                    query_plans=[dict(query='q', cost=10, frequency=1)], optimal=True,
                    optimal_for_supplied_plans=True, upper_bound=0, absolute_gap=0,
                    relative_gap_to_upper_bound=0, certificate=dict(integer_objective=0, objective_scale=1,
                        strict_improvement_status='INFEASIBLE'), statistics=dict(status='OPTIMAL',
                        strict_improvement_status='INFEASIBLE', coefficient_rounding=False,
                        relative_gap_limit=0, absolute_gap_limit=0, response='status: OPTIMAL',
                        strict_improvement_response='status: INFEASIBLE'))
                save(directory / 'selection.json', decision)
                save(directory / 'deployment-selection.json', decision)
                rows.append(dict(budget_bytes=budget, method=method, selected=[], selected_count=0,
                    storage_bytes=0, actual_storage_bytes=0, complete_plan_cost=10, status='passed',
                    decision=str(directory / 'deployment-selection.json'), configuration_id='no-index',
                    configuration_path=str(folder), validated_queries=1, weighted_total_seconds=300,
                    weighted_average_ms=3, speedup=1))
        save(self.root / 'results.json', dict(configuration=cfg, results=rows))
        save(self.root / 'measurement-complete.json', dict(status='passed_correct_query_measurements',
            runtime_costs_used_to_reselect=False, historical_timing_samples_reused=False,
            method_budget_cases=20, unique_catalogs=1, validated_query_cases=20, executed_samples=6,
            evidence_sha256={str(self.root / 'results.json'): sha(self.root / 'results.json')}))

    def test_replay_full_report_with_compact_runtime_checkpoint_and_shared_catalog(self):
        audit, rows, _, _ = Audit(self.root).run()
        self.assertEqual(audit['status'], 'passed_evidence_audit')
        self.assertEqual(audit['executed_samples'], 6)
        self.assertEqual(len(rows), 20)
        self.assertEqual(len(audit['opt_certificates']), 5)

    def test_candidate_space_must_match_independent_fresh_source(self):
        changed = copy.deepcopy(self.problem)
        changed['candidates'][0]['size_bytes'] = 1
        save(self.selection / 'estimated/problem.json', changed)
        with self.assertRaisesRegex(ValueError, 'Candidate storage price'):
            Audit(self.root).run()

    def test_frozen_binary_contents_must_still_match_snapshot(self):
        (self.base / 'engine/libneug.so').write_bytes(b'replaced binary')
        with self.assertRaisesRegex(ValueError, 'Frozen evidence changed'):
            Audit(self.root).run()

    def test_reused_batch_requires_a_frozen_origin(self):
        path = self.selection / 'estimated/batches/0000/completed.json'
        checkpoint = json.loads(path.read_text())
        checkpoint['independent_prices_reused'] = True
        checkpoint['metadata_preparations'] = 0
        save(path, checkpoint)
        with self.assertRaisesRegex(ValueError, 'Batch reuse differs'):
            Audit(self.root).run()

    def test_unrecorded_reuse_marker_is_not_reported_as_fresh_pricing(self):
        save(self.selection / 'estimated/batches/0000/reuse.json', {'prior_run': 'unknown'})
        with self.assertRaisesRegex(ValueError, 'Unrecorded reuse evidence'):
            Audit(self.root).run()


class ReusedMaterializationReportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.folder, self.old = self.base / 'new', self.base / 'old'
        self.cfg = dict(engine_digest='new-engine', database='/source', database_snapshot=[['data', 1, 2]])
        self.builds = {'i': {'commands': ['FILL Example FROM (MATCH(a:P) RETURN a)']}}
        self.selected = ['i']
        self.identity = dict(selected=['i'], engine_digest='old-engine', builds_sha256=digest(self.builds))
        save(self.old / 'selected.json', self.identity)
        prior = dict(selected=['i'], storage_bytes=5, storage={'i': dict(value=5, unit='bytes',
            allocated_file_growth_bytes=3, metadata_allowance_bytes=2, file_growth_bytes={'index': 3})},
            database_snapshot=[['data', 1, 2], ['index', 3, 4]], build_wall_seconds=4)
        save(self.old / 'build-complete.json', prior)
        self.experiment, self.campaign = self.base / 'source-experiment.json', self.base / 'old-results.json'
        save(self.experiment, {key: self.cfg[key] for key in ('database', 'database_snapshot')})
        save(self.campaign, dict(configuration={**self.cfg, 'engine_digest': 'old-engine'}, results=[dict(
            status='passed', selected=['i'], actual_storage_bytes=5, configuration_path=str(self.old))]))
        self.deployment = {**prior, 'materialization_reused': True, 'build_wall_seconds': 0,
                           'historical_build_wall_seconds': 4, 'source_configuration': str(self.old)}
        save(self.folder / 'selected.json', {**self.identity, 'engine_digest': 'new-engine'})
        save(self.folder / 'clone-complete.json', dict(source=str(self.old / 'database'),
            source_snapshot=prior['database_snapshot'], clone_snapshot=prior['database_snapshot']))
        self.reused = dict(selected=['i'], measurement_engine_digest='new-engine',
            source_measurement_engine_digest='old-engine', source_materialization_engine_digest='old-engine',
            builds_sha256=digest(self.builds), actual_storage_bytes=5, timing_samples_reused=False,
            source_database='/source', source_database_snapshot_sha256=digest(self.cfg['database_snapshot']),
            source_configuration=str(self.old), source_experiment=str(self.experiment),
            source_campaign_results=str(self.campaign), source_json_sha256={str(path): sha(path) for path in
                (self.old / 'selected.json', self.old / 'build-complete.json', self.experiment, self.campaign)})
        save(self.folder / 'reuse.json', self.reused)

    def check(self):
        save(self.folder / 'build-complete.json', self.deployment)
        audit = Audit(self.folder)
        result = audit.materialization(self.cfg, self.folder, self.selected, self.builds, self.deployment)
        return audit, result

    def chain(self):
        original, campaign = self.base / 'original', self.base / 'original-results.json'
        prior = json.loads((self.old / 'build-complete.json').read_text())
        save(original / 'selected.json', {**self.identity, 'engine_digest': 'original-engine'})
        save(original / 'build-complete.json', prior)
        save(campaign, dict(configuration={**self.cfg, 'engine_digest': 'original-engine'}, results=[dict(
            status='passed', selected=['i'], actual_storage_bytes=5, configuration_path=str(original))]))
        earlier = {**self.reused, 'measurement_engine_digest': 'old-engine',
            'source_measurement_engine_digest': 'original-engine',
            'source_materialization_engine_digest': 'original-engine',
            'source_configuration': str(original), 'source_campaign_results': str(campaign),
            'source_json_sha256': {str(path): sha(path) for path in
                (original / 'selected.json', original / 'build-complete.json', self.experiment, campaign)}}
        save(self.old / 'reuse.json', earlier)
        save(self.old / 'build-complete.json', {**prior, 'materialization_reused': True,
            'source_configuration': str(original), 'historical_build_wall_seconds': 4, 'build_wall_seconds': 0})
        save(self.old / 'clone-complete.json', dict(source=str(original / 'database'),
            source_snapshot=prior['database_snapshot'], clone_snapshot=prior['database_snapshot']))
        self.reused['source_materialization_engine_digest'] = 'original-engine'
        for name in ('build-complete.json', 'reuse.json', 'clone-complete.json'):
            self.reused['source_json_sha256'][str(self.old / name)] = sha(self.old / name)
        save(self.folder / 'reuse.json', self.reused)
        return original, campaign, earlier

    def test_complete_reuse_records_all_source_evidence(self):
        audit, record = self.check()
        self.assertEqual(record, self.reused)
        for path in (self.old / 'build-complete.json', self.folder / 'reuse.json',
                     self.experiment, self.campaign, self.folder / 'clone-complete.json'):
            self.assertIn(str(path), audit.hashes)

    def test_changed_frozen_source_is_rejected(self):
        save(self.old / 'selected.json', {**self.identity, 'engine_digest': 'changed'})
        with self.assertRaisesRegex(ValueError, 'Frozen materialization evidence changed'):
            self.check()

    def test_missing_reuse_evidence_or_missing_reuse_flag_is_rejected(self):
        self.deployment['materialization_reused'] = False
        with self.assertRaisesRegex(ValueError, 'missing or unrecorded'):
            self.check()
        self.deployment['materialization_reused'] = True
        (self.folder / 'reuse.json').unlink()
        with self.assertRaisesRegex(ValueError, 'missing or unrecorded'):
            self.check()

    def test_source_snapshot_timing_or_builder_mismatch_is_rejected(self):
        for change, message in (({'source_database_snapshot_sha256': 'changed'}, 'source database snapshot'),
                                ({'timing_samples_reused': True}, 'timing policy'),
                                ({'source_materialization_engine_digest': 'other'}, 'Original materialization engine')):
            with self.subTest(change=change):
                save(self.folder / 'reuse.json', {**self.reused, **change})
                with self.assertRaisesRegex(ValueError, message):
                    self.check()

    def test_quarantined_source_is_rejected(self):
        save(self.old / 'DO_NOT_REUSE_OR_MEASURE.json', {'status': 'interrupted'})
        with self.assertRaisesRegex(ValueError, 'quarantined'):
            self.check()

    def test_complete_multihop_reuse_checks_terminal_builder_and_all_hashes(self):
        original, campaign, _ = self.chain()
        audit, record = self.check()
        self.assertEqual(record['source_materialization_engine_digest'], 'original-engine')
        for path in (original / 'selected.json', original / 'build-complete.json', campaign):
            self.assertIn(str(path), audit.hashes)
        save(original / 'selected.json', {'engine_digest': 'changed'})
        with self.assertRaisesRegex(ValueError, 'Frozen materialization evidence changed'):
            self.check()

    def test_missing_source_experiment_or_campaign_hash_is_rejected(self):
        for path in (self.experiment, self.campaign):
            with self.subTest(path=path):
                changed = copy.deepcopy(self.reused)
                del changed['source_json_sha256'][str(path)]
                save(self.folder / 'reuse.json', changed)
                with self.assertRaisesRegex(ValueError, 'omitted required source evidence'):
                    self.check()

    def test_missing_explicit_ancestor_paths_is_rejected(self):
        for field in ('source_experiment', 'source_campaign_results'):
            with self.subTest(field=field):
                changed = copy.deepcopy(self.reused)
                del changed[field]
                save(self.folder / 'reuse.json', changed)
                with self.assertRaisesRegex(ValueError, 'Incomplete materialization ancestry'):
                    self.check()

    def test_valid_hash_of_wrong_campaign_cannot_prove_source_identity(self):
        previous = json.loads(self.campaign.read_text())
        previous['configuration']['database_snapshot'] = [['different-source', 10, 20]]
        save(self.campaign, previous)
        self.reused['source_json_sha256'][str(self.campaign)] = sha(self.campaign)
        save(self.folder / 'reuse.json', self.reused)
        with self.assertRaisesRegex(ValueError, 'source database snapshot'):
            self.check()

    def test_valid_hash_of_campaign_row_requires_passed_same_catalog_and_space(self):
        original = json.loads(self.campaign.read_text())
        for change in ({'status': 'partial'}, {'selected': ['other']}, {'actual_storage_bytes': 4},
                       {'configuration_path': str(self.base / 'other')}):
            with self.subTest(change=change):
                previous = copy.deepcopy(original)
                previous['results'][0].update(change)
                save(self.campaign, previous)
                self.reused['source_json_sha256'][str(self.campaign)] = sha(self.campaign)
                save(self.folder / 'reuse.json', self.reused)
                with self.assertRaisesRegex(ValueError, 'passed source campaign row'):
                    self.check()

    def test_matching_claims_cannot_replace_the_terminal_builder(self):
        _, _, earlier = self.chain()
        earlier['source_materialization_engine_digest'] = 'invented-builder'
        save(self.old / 'reuse.json', earlier)
        self.reused['source_materialization_engine_digest'] = 'invented-builder'
        self.reused['source_json_sha256'][str(self.old / 'reuse.json')] = sha(self.old / 'reuse.json')
        save(self.folder / 'reuse.json', self.reused)
        with self.assertRaisesRegex(ValueError, 'Original materialization engine differs'):
            self.check()

    def test_deeper_ancestor_cannot_omit_its_completed_catalog(self):
        original, _, earlier = self.chain()
        del earlier['source_json_sha256'][str(original / 'build-complete.json')]
        save(self.old / 'reuse.json', earlier)
        self.reused['source_json_sha256'][str(self.old / 'reuse.json')] = sha(self.old / 'reuse.json')
        save(self.folder / 'reuse.json', self.reused)
        with self.assertRaisesRegex(ValueError, 'omitted required source evidence'):
            self.check()

    def test_cyclic_ancestry_is_rejected_before_following_its_hashes(self):
        _, _, earlier = self.chain()
        earlier['source_configuration'] = str(self.folder)
        save(self.old / 'reuse.json', earlier)
        self.reused['source_json_sha256'][str(self.old / 'reuse.json')] = sha(self.old / 'reuse.json')
        save(self.folder / 'reuse.json', self.reused)
        with self.assertRaisesRegex(ValueError, 'Cyclic materialization reuse evidence'):
            self.check()

    def test_clone_snapshot_must_link_the_complete_source_and_destination(self):
        path = self.folder / 'clone-complete.json'
        clone = json.loads(path.read_text())
        clone['source_snapshot'] = [['other-catalog', 1, 2]]
        save(path, clone)
        with self.assertRaisesRegex(ValueError, 'clone snapshot is not linked'):
            self.check()

    def test_deeper_timing_reuse_and_quarantine_are_rejected(self):
        original, _, earlier = self.chain()
        earlier['timing_samples_reused'] = True
        save(self.old / 'reuse.json', earlier)
        self.reused['source_json_sha256'][str(self.old / 'reuse.json')] = sha(self.old / 'reuse.json')
        save(self.folder / 'reuse.json', self.reused)
        with self.assertRaisesRegex(ValueError, 'timing policy'):
            self.check()
        earlier['timing_samples_reused'] = False
        save(self.old / 'reuse.json', earlier)
        self.reused['source_json_sha256'][str(self.old / 'reuse.json')] = sha(self.old / 'reuse.json')
        save(self.folder / 'reuse.json', self.reused)
        save(original / 'DO_NOT_REUSE_OR_MEASURE.json', {'status': 'interrupted'})
        with self.assertRaisesRegex(ValueError, 'quarantined'):
            self.check()


if __name__ == '__main__':
    unittest.main()
