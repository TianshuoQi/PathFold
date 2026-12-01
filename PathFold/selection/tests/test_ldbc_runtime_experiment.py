"""Complete online requests and actual space under arbitrary GB budgets."""
import copy
from fractions import Fraction
import hashlib
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import yaml

from selection.ldbc_literal_history import design_history
from selection.ldbc_runtime_experiment import (Experiment, common_schema_commands, original_requests,
    producer_diagnostic_input, storage_record, validate_producer_diagnostics, validate_timing,
    validate_deployment_selection, resolve_benchmark_revision, validate_executed_plans, sha)
from selection.optimizer import _Problem, evaluate
from selection.select import METHODS, save
from myscripts.index_runtime_batches import runner_environment
from myscripts.statistics_collection_options import DEFAULTS


class ExecutedPlanEvidenceTests(unittest.TestCase):
    def test_original_statement_count_and_plan_hashes_are_required(self):
        text = 'physical producer'
        evidence = dict(physical_plan=text, sha256=hashlib.sha256(text.encode()).hexdigest())
        sample = dict(execution_plan_source='executed_cache_entry', execution_plans=[evidence, evidence])
        query = dict(online_commands=['MATCH(n) SET n.x=1'])
        validate_executed_plans(dict(samples=[sample]), query)
        for mutation in ('missing', 'hash', 'source', 'empty'):
            row = dict(samples=[copy.deepcopy(sample)])
            if mutation == 'missing': row['samples'][0]['execution_plans'].pop()
            if mutation == 'hash': row['samples'][0]['execution_plans'][0]['sha256'] = 'bad'
            if mutation == 'source': row['samples'][0]['execution_plan_source'] = 'separate_prepare'
            if mutation == 'empty': row['samples'] = []
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                validate_executed_plans(row, query)


class BenchmarkRevisionTests(unittest.TestCase):
    """Actual file identities and runtime binding; no executable is started."""
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.engine, self.overlay = self.root / 'engine', self.root / 'benchmark-revision'
        self.engine.mkdir()
        self.overlay.mkdir()
        for name in ('benchmark_index_queries', 'libneug.so', 'estimate_index_queries', 'check_index_rewrites'):
            (self.engine / name).write_text('frozen ' + name)
        self.parent = self.engine / 'benchmark_index_queries'
        self.library = self.engine / 'libneug.so'
        self.snapshot_path = self.engine / 'snapshot.json'
        save(self.snapshot_path, dict(status='targeted_regressions_passed', pending_regressions=[],
            files_sha256={str(path): sha(path) for path in self.engine.iterdir()}))
        self.benchmark = self.overlay / 'benchmark_index_queries'
        self.benchmark.write_text('revised response serializer')
        self.benchmark.chmod(0o755)
        self.source_patch = self.overlay / 'source.patch'
        self.source_patch.write_text('response scratch allocator lifetime repair')
        self.validation = self.overlay / 'validation.json'
        save(self.validation, dict(status='passed', result_protocol_unchanged=True))
        self.manifest = dict(schema_version=1, kind='benchmark_result_serialization_revision_v1', status='validated',
            base_engine_snapshot=str(self.snapshot_path), base_engine_snapshot_sha256=sha(self.snapshot_path),
            benchmark=str(self.benchmark), benchmark_sha256=sha(self.benchmark),
            library=str(self.library), library_sha256=sha(self.library), parent_benchmark_sha256=sha(self.parent),
            source_patch=str(self.source_patch), source_patch_sha256=sha(self.source_patch),
            artifact_sha256={str(self.validation): sha(self.validation)},
            changes_execution_engine=False, changes_query_timer=False)
        self.revision_path = self.overlay / 'revision.json'
        save(self.revision_path, self.manifest)
        self.frozen_engine = {str(path): sha(path) for path in self.engine.iterdir()}

    def experiment(self, *, revised=True):
        history, preparation = self.root / 'history', self.root / 'preparation'
        for name in ('workload.json', 'lineage.json', 'manifest.json', 'history.json'):
            save(history / name, {})
        save(preparation / 'source-reference.json', dict(source=str(self.root / 'original'), source_snapshot=[]))
        save(preparation / 'baseline/clone-complete.json', {})
        save(preparation / 'normalization.json', {})
        save(preparation / 'prepare/source-statistics/schema.yaml', {})
        save(preparation / 'prepare/source-statistics/statistics.json', {})
        save(preparation / 'prepare/source-statistics/policy.json', dict(limits=DEFAULTS))
        args = SimpleNamespace(runtime_root=self.root / 'runtime', selection_root=self.root / 'selection',
            preparation_root=preparation, engine=self.engine, baseline=preparation / 'baseline/database',
            history_root=history, statistics_policy=None, query_timeout=3600, build_timeout=7200, max_rows=100000)
        if revised:
            args.benchmark_revision = self.revision_path
        with patch('selection.ldbc_runtime_experiment.validate_lineage'), \
                patch('selection.ldbc_runtime_experiment.original_requests', return_value=[]), \
                patch('selection.ldbc_runtime_experiment.common_schema_commands', return_value=[]), \
                patch('selection.ldbc_runtime_experiment.normalization_contract', return_value=(
                    dict(normalized_snapshot=[], engine=str(self.engine)), preparation / 'normalization.json', [])):
            return Experiment(args)

    def test_valid_revision_pins_all_evidence_without_changing_base_engine(self):
        result = resolve_benchmark_revision(self.engine, self.revision_path)
        expected = [self.revision_path, self.snapshot_path, self.parent, self.library,
                    self.benchmark, self.source_patch, self.validation]
        self.assertEqual(result['input_sha256'], {str(path): sha(path) for path in expected})
        self.assertEqual(result['revision_manifest'], str(self.revision_path))
        self.assertEqual(result['revision_sha256'], sha(self.revision_path))
        self.assertEqual(self.frozen_engine, {str(path): sha(path) for path in self.engine.iterdir()})

    def test_revised_runtime_binds_measurement_separately_from_model_engine(self):
        experiment = self.experiment()
        self.assertEqual(experiment.runner, self.benchmark)
        self.assertEqual(experiment.config['engine'], str(self.engine))
        self.assertEqual(experiment.config['engine_snapshot_sha256'], self.manifest['base_engine_snapshot_sha256'])
        self.assertEqual(experiment.config['benchmark_revision'], experiment.benchmark_revision)
        self.assertEqual(experiment.config['runs'], 3)
        self.assertEqual(experiment.config['warmup'], 1)
        self.assertEqual(experiment.config['query_timeout_seconds'], 3600)
        for name, expected in experiment.benchmark_revision['input_sha256'].items():
            self.assertEqual(experiment.config['input_sha256'][name], expected)
        self.assertEqual(json.loads((experiment.root / 'runtime-manifest.json').read_text()), experiment.config)
        self.assertEqual(self.frozen_engine, {str(path): sha(path) for path in self.engine.iterdir()})

    def test_legacy_runtime_uses_original_runner_without_revision_fields(self):
        experiment = self.experiment(revised=False)
        self.assertEqual(experiment.runner, self.parent)
        self.assertIsNone(experiment.benchmark_revision)
        self.assertNotIn('benchmark_revision', experiment.config)
        self.assertNotIn(str(self.revision_path), experiment.pins)

    def test_existing_runtime_context_cannot_be_rebound_to_another_runner(self):
        self.experiment(revised=False)
        with self.assertRaisesRegex(ValueError, 'Frozen runtime context changed'):
            self.experiment()

    def test_missing_invalid_or_unvalidated_revision_is_rejected(self):
        self.revision_path.unlink()
        with self.assertRaisesRegex(ValueError, 'manifest is missing'):
            self.experiment()
        self.revision_path.write_text('{not-json')
        with self.assertRaisesRegex(ValueError, 'Cannot read benchmark revision'):
            resolve_benchmark_revision(self.engine, self.revision_path)
        for field, value in [('schema_version', True), ('schema_version', 2), ('kind', 'arbitrary_runner'),
                ('status', 'prepared'), ('changes_execution_engine', True), ('changes_query_timer', True),
                ('changes_query_timer', 0)]:
            with self.subTest(field=field, value=value):
                save(self.revision_path, {**self.manifest, field: value})
                with self.assertRaisesRegex(ValueError, 'serialization-only'):
                    resolve_benchmark_revision(self.engine, self.revision_path)

    def test_wrong_base_snapshot_or_unfinished_base_is_rejected(self):
        other = self.root / 'another-snapshot.json'
        other.write_bytes(self.snapshot_path.read_bytes())
        save(self.revision_path, {**self.manifest, 'base_engine_snapshot': str(other)})
        with self.assertRaisesRegex(ValueError, 'another base engine'):
            resolve_benchmark_revision(self.engine, self.revision_path)
        snapshot = json.loads(self.snapshot_path.read_text())
        snapshot['pending_regressions'] = ['unfinished']
        save(self.snapshot_path, snapshot)
        save(self.revision_path, {**self.manifest, 'base_engine_snapshot_sha256': sha(self.snapshot_path)})
        with self.assertRaisesRegex(ValueError, 'completed base engine'):
            resolve_benchmark_revision(self.engine, self.revision_path)

    def test_parent_benchmark_identity_and_bytes_are_checked(self):
        save(self.revision_path, {**self.manifest, 'parent_benchmark_sha256': '0' * 64})
        with self.assertRaisesRegex(ValueError, 'parent benchmark differs'):
            resolve_benchmark_revision(self.engine, self.revision_path)
        save(self.revision_path, self.manifest)
        self.parent.write_text('replaced parent executable')
        with self.assertRaisesRegex(ValueError, 'file changed: parent_benchmark'):
            resolve_benchmark_revision(self.engine, self.revision_path)

    def test_library_requires_original_path_and_snapshot_hash(self):
        copy_path = self.overlay / 'libneug.so'
        copy_path.write_bytes(self.library.read_bytes())
        save(self.revision_path, {**self.manifest, 'library': str(copy_path)})
        with self.assertRaisesRegex(ValueError, 'unchanged base engine library'):
            resolve_benchmark_revision(self.engine, self.revision_path)
        self.library.write_text('modified engine implementation')
        save(self.revision_path, {**self.manifest, 'library_sha256': sha(self.library)})
        with self.assertRaisesRegex(ValueError, 'unchanged base engine library'):
            resolve_benchmark_revision(self.engine, self.revision_path)

    def test_runner_must_be_separate_canonical_and_executable(self):
        for name in (str(self.parent), str(self.overlay / '..' / self.overlay.name / self.benchmark.name),
                     self.benchmark.name):
            with self.subTest(name=name):
                expected = sha(self.parent) if name == str(self.parent) else sha(self.benchmark)
                save(self.revision_path, {**self.manifest, 'benchmark': name, 'benchmark_sha256': expected})
                with self.assertRaises(ValueError):
                    resolve_benchmark_revision(self.engine, self.revision_path)
        save(self.revision_path, self.manifest)
        self.benchmark.chmod(0o644)
        with self.assertRaisesRegex(ValueError, 'separate executable'):
            resolve_benchmark_revision(self.engine, self.revision_path)

    def test_missing_or_tampered_patch_and_validation_evidence_is_rejected(self):
        for field in ('source_patch_sha256', 'artifact_sha256'):
            with self.subTest(field=field):
                changed = {**self.manifest, field: '0' * 64 if field == 'source_patch_sha256' else {}}
                save(self.revision_path, changed)
                with self.assertRaises(ValueError):
                    resolve_benchmark_revision(self.engine, self.revision_path)
        save(self.revision_path, self.manifest)
        self.validation.write_text('changed validation')
        with self.assertRaisesRegex(ValueError, 'validation artifact'):
            resolve_benchmark_revision(self.engine, self.revision_path)
        self.validation.unlink()
        with self.assertRaisesRegex(ValueError, 'canonical file'):
            resolve_benchmark_revision(self.engine, self.revision_path)

    def test_post_binding_tampering_is_rejected_before_engine_guard(self):
        experiment = self.experiment()
        self.benchmark.write_text('new unreviewed runner')
        with patch('selection.ldbc_runtime_experiment.EngineGuard') as guard, \
                patch.dict(os.environ):
            with self.assertRaisesRegex(ValueError, 'Benchmark revision input changed'):
                experiment.runtime_guard()
            guard.assert_not_called()
        with self.assertRaisesRegex(ValueError, 'Runtime input changed'):
            experiment.verify(external=False)

    def test_validation_artifacts_remain_pinned_after_binding(self):
        experiment = self.experiment()
        self.validation.write_text('changed validation after runtime binding')
        with self.assertRaisesRegex(ValueError, 'Runtime input changed'):
            experiment.verify(external=False)

    def test_guard_checks_actually_resolved_library_and_does_not_cache_failure(self):
        experiment = self.experiment()
        wrong = SimpleNamespace(paths=[self.benchmark, self.overlay / 'libneug.so'])
        correct = SimpleNamespace(paths=[self.benchmark, self.library])
        with patch('selection.ldbc_runtime_experiment.EngineGuard', side_effect=[wrong, correct]) as guard, \
                patch.dict(os.environ):
            with self.assertRaisesRegex(ValueError, 'does not resolve the frozen library'):
                experiment.runtime_guard()
            self.assertIsNone(experiment.guard)
            self.assertIs(experiment.runtime_guard(), correct)
            self.assertEqual(os.environ['LD_LIBRARY_PATH'], str(self.engine))
            self.assertEqual([call.args for call in guard.call_args_list], [(self.benchmark,), (self.benchmark,)])


class RuntimeAccountingTests(unittest.TestCase):
    def test_peak_build_and_online_growth_only_get_matched_base_file_credits(self):
        builds = {'v': {'commands': ['ALTER TABLE X ADD a INT64', 'FILL X(a) FROM (RETURN 1,1)']}}
        result = storage_record({'base': 100, 'changed': 100},
            {'base': 150, 'changed': 190, 'index': 500}, builds, ['v'],
            after_queries={'base': 180, 'changed': 120, 'index': 400},
            control_before={'base': 100, 'changed': 120},
            control_after={'base': 170, 'changed': 500, 'index': 1000})
        self.assertEqual(result['peak_allocated_growth_bytes'], 670)
        self.assertEqual(result['original_query_control_file_credits'], {'base': 70})
        self.assertEqual(result['actual_storage_bytes'], 600 + 4096)

    def test_index_free_workload_growth_is_recorded_separately(self):
        result = storage_record({'base': 10}, {'base': 10}, {}, [], after_queries={'base': 20})
        self.assertEqual(result['actual_storage_bytes'], 0)
        self.assertEqual(result['index_free_original_workload_growth_bytes'], 10)

    def test_bi15_producer_is_preserved_and_its_property_is_in_the_common_schema(self):
        bundle = design_history(include_all_families=True)
        workload = bundle['workload']
        requests = original_requests(workload)
        self.assertEqual(sum(row['count'] for row in requests), 100000)
        by_id = {row['request']['id']: row['request'] for row in requests}
        for row in bundle['lineage']['records'].values():
            if row['family'] == 'bi15':
                self.assertTrue(by_id[row['query_id']]['online_commands'])
                self.assertTrue(all('SET ' in command for command in by_id[row['query_id']]['online_commands']))
        schema = {'schema': {'edge_types': [{'type_name': 'KNOWS', 'properties': []}]}}
        commands = common_schema_commands(workload, schema)
        self.assertEqual(commands, ['ALTER TABLE `KNOWS` ADD `bi20_weight` DOUBLE;',
            'ALTER TABLE `KNOWS` ADD `weight` DOUBLE;', 'ALTER TABLE `KNOWS` ADD `weight_bi19` DOUBLE;'])
        conflict = copy.deepcopy(schema)
        conflict['schema']['edge_types'][0]['properties'] = [{'property_name': 'weight'}]
        with self.assertRaises(ValueError):
            common_schema_commands(workload, conflict)


class RuntimeSelectionCertificateTests(unittest.TestCase):
    def setUp(self):
        from selection.complete_plan_admission import admit_complete_plan_candidates
        from selection.tests.test_complete_plan_admission import fixture, priced
        native, prepared, storage = fixture()
        projected, prices, _ = admit_complete_plan_candidates(native, prepared, storage)
        self.problem = priced(projected, prepared, prices)
        self.problem['execution_policy'] = dict(runtime_measurements_used_for_selection=False,
                                                implicit_rewrite_is_validation_only=True)
        self.selected = ['a', 'helper']
        self.decision = evaluate(self.problem, self.selected)
        self.summary = self.summary_for(self.problem['budget_bytes'], self.decision)

    @staticmethod
    def summary_for(budget, decision):
        cost = sum((Fraction(row['frequency']) * Fraction(row['cost'])
                    for row in decision['query_plans']), Fraction())
        return dict(budget_bytes=budget, method='plan-exact', selection_status='completed',
            selected=decision['selected'], selected_count=len(decision['selected']),
            storage_bytes=decision['size_bytes'], complete_plan_gain=decision['objective'],
            complete_plan_cost=str(cost))

    def test_unread_native_candidate_cannot_bypass_admitted_domain(self):
        decision = dict(self.decision, selected=['orphan'])
        row = dict(self.summary, selected=['orphan'])
        with self.assertRaisesRegex(ValueError, 'outside the admitted mathematical pool'):
            validate_deployment_selection(self.problem, row, decision)

    def test_every_mathematical_certificate_field_is_rechecked(self):
        for field in ('objective', 'size_bytes', 'budget_bytes', 'resource_usage', 'resource_limits',
                      'build_order', 'query_plans', 'cost_breakdown', 'feasible', 'violations',
                      'plan_universe', 'execution_policy'):
            with self.subTest(field=field):
                decision = copy.deepcopy(self.decision)
                decision[field] = 'changed'
                with self.assertRaisesRegex(ValueError, 'certificate differs'):
                    validate_deployment_selection(self.problem, self.summary, decision)
                decision = copy.deepcopy(self.decision)
                decision.pop(field)
                with self.assertRaisesRegex(ValueError, 'certificate differs'):
                    validate_deployment_selection(self.problem, self.summary, decision)

    def test_dependency_conflict_resource_and_budget_violations_are_rejected(self):
        for defect in ('dependency', 'conflict', 'resource', 'budget'):
            with self.subTest(defect=defect):
                problem, row, decision = map(copy.deepcopy, (self.problem, self.summary, self.decision))
                if defect == 'dependency':
                    row['selected'] = decision['selected'] = ['a']
                elif defect == 'conflict':
                    row['selected'] = decision['selected'] = ['a', 'b', 'helper']
                elif defect == 'resource':
                    problem['resource_limits']['labels'] = 1
                else:
                    row['budget_bytes'] = 4
                with self.assertRaisesRegex(ValueError, 'violates its mathematical constraints'):
                    validate_deployment_selection(problem, row, decision)

    def test_summary_objective_storage_count_and_full_request_cost_are_checked(self):
        for field in ('complete_plan_gain', 'storage_bytes', 'selected_count', 'complete_plan_cost'):
            with self.subTest(field=field):
                row = dict(self.summary, **{field: 'changed'})
                with self.assertRaisesRegex(ValueError, 'summary differs'):
                    validate_deployment_selection(self.problem, row, self.decision)

    def test_call_local_model_reuse_does_not_change_the_original_budget(self):
        model = _Problem(self.problem)
        before = copy.deepcopy(self.problem)
        other = dict(self.problem, budget_bytes=9)
        decision = evaluate(other, self.selected)
        row = self.summary_for(9, decision)
        self.assertEqual(validate_deployment_selection(model, row, decision), decision)
        self.assertEqual(model.budget, Fraction(self.problem['budget_bytes']))
        self.assertEqual(self.problem, before)


class RuntimeProjectedAttachmentTests(unittest.TestCase):
    def setUp(self):
        from selection.complete_plan_admission import VERSION, admit_complete_plan_candidates
        from selection.ldbc_generated_experiment import PLAN_ADMISSION_ARTIFACTS, query_id
        from selection.native_resources import apply_native_resources
        from selection.tests.test_complete_plan_admission import fixture, priced
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name)
        experiment = Experiment.__new__(Experiment)
        experiment.selection, experiment.history, experiment.root = base / 'selection', base / 'history', base / 'runtime'
        experiment.config = dict(engine_snapshot_sha256='frozen-engine')
        native, prepared, storage = fixture()
        aliases = {'q': query_id('RETURN 1'), 'idle': query_id('RETURN 2')}
        for row, count in zip(native['input']['queries'][:2], (30000, 70000)):
            row.update(id=aliases[row['id']], count=count, frequency_exact=str(Fraction(count, 100000)))
            row['executions'] = [dict(id='execution-' + row['id'], template=row['id'], count=count, parameters={})]
        for use in native['uses']:
            owner, suffix = use['source'].split('/', 1)
            use['source'] = aliases.get(owner, owner) + '/' + suffix
        prepared['queries'] = {aliases[key]: value for key, value in prepared['queries'].items()}
        for plan in prepared['pending_plans']:
            plan['query_id'] = aliases['q']
            plan['evidence']['components'][0]['owner'] = aliases['q']
        for record in prepared['job_records'].values():
            record['owner'] = aliases['q']
        projected = admit_complete_plan_candidates(native, prepared, storage)
        problem = priced(projected[0], prepared, projected[1])
        for row, count in zip(problem['queries'], (30000, 70000)):
            row.update(id=aliases[row['id']], frequency=str(Fraction(count, 100000)))
        problem['execution_policy'] = dict(runtime_measurements_used_for_selection=False,
                                           implicit_rewrite_is_validation_only=True)
        capacity = dict(edge_label_frontier=253, active_edge_labels=1,
                        maximum_edge_label_frontier=255, label_bits=8, source='opened_database_schema')
        schema = dict(schema=dict(edge_types=[dict(type_name='BASE', type_id=0)]), native_label_capacity=capacity)
        builds = {candidate['id']: dict(commands=['CREATE REL TABLE R_' + candidate['id'].replace('-', '_') +
                  '(FROM P TO P)'], branches=[dict(target='R_' + candidate['id'].replace('-', '_'),
                  ddl=['CREATE REL TABLE R_' + candidate['id'].replace('-', '_') + '(FROM P TO P)'])])
                  for candidate in native['candidates']}
        problem = apply_native_resources(problem, schema, builds)
        experiment.workload = dict(queries=copy.deepcopy(native['input']['queries'][:2]))
        experiment.requests = [dict(request=dict(id=row['id'])) for row in experiment.workload['queries']]
        experiment.prepare = lambda: dict(native_label_capacity=capacity)
        save(experiment.history / 'workload.json', experiment.workload)
        source = experiment.selection / 'source'
        save(source / 'plans/native-enumeration.json', native)
        save(source / 'plans/prepared.json', prepared)
        save(source / 'plans/native-builds.json', builds)
        save(source / 'catalog/completed.json', storage)
        schema_path = source / 'prepare/schema.yaml'
        schema_path.parent.mkdir(parents=True)
        schema_path.write_text(yaml.safe_dump(schema))
        for name, value in zip(PLAN_ADMISSION_ARTIFACTS, projected):
            save(source / name, value)
        self.problem_path = experiment.selection / 'estimated/problem.json'
        save(self.problem_path, problem)
        manifest = dict(engine_snapshot_sha256='frozen-engine', budgets_bytes=[7],
            input_sha256={str((experiment.history / 'workload.json').resolve()): sha(experiment.history / 'workload.json')},
            complete_plan_candidate_gate=VERSION, native_resource_capacity_required=True)
        save(experiment.selection / 'experiment-manifest.json', manifest)
        generation = dict(selectable_candidate_count=3,
            artifact_sha256={str(path): sha(path) for path in source.rglob('*') if path.is_file()})
        save(experiment.selection / 'generation-complete.json', generation)
        save(experiment.selection / 'estimate-complete.json', dict(status='passed', problem_sha256=sha(self.problem_path)))
        rows = []
        self.decision_paths = []
        for method in METHODS.values():
            decision = evaluate(problem, ['a', 'helper'])
            row = RuntimeSelectionCertificateTests.summary_for(7, decision)
            row['method'] = method
            rows.append(row)
            path = experiment.selection / 'selections/7' / method / 'deployment-selection.json'
            save(path, decision)
            self.decision_paths.append(path)
        self.summary_path = experiment.selection / 'selection-summary.json'
        save(self.summary_path, rows)
        self.complete_path = experiment.selection / 'selection-complete.json'
        save(self.complete_path, dict(status='passed', query_timings_used_for_selection=False,
            problem_sha256=sha(self.problem_path), summary_sha256=sha(self.summary_path)))
        self.experiment, self.problem, self.builds = experiment, problem, builds

    def test_projected_model_attaches_against_full_native_catalogue_and_resource_proof(self):
        original_init = _Problem.__init__
        models = []
        def counted(model, data):
            models.append(model)
            original_init(model, data)
        with patch.object(_Problem, '__init__', counted):
            attachment, builds, native = self.experiment.selection_attachment()
        self.assertEqual(len(models), 1)
        self.assertEqual(attachment['status'], 'passed')
        self.assertEqual(len(attachment['cases']), 4)
        self.assertEqual(len(self.problem['candidates']), 3)
        self.assertEqual(len(builds), 5)
        self.assertEqual(len(native['candidates']), 5)
        self.assertEqual(self.problem['resource_limits']['native_edge_labels'], 2)
        self.assertTrue(all(case['selected'] == ['a', 'helper'] for case in attachment['cases']))

    def test_original_catalogue_candidate_in_both_summary_and_decision_is_rejected(self):
        rows = json.loads(self.summary_path.read_text())
        rows[0]['selected'] = ['orphan', 'orphan-helper']
        save(self.summary_path, rows)
        complete = json.loads(self.complete_path.read_text())
        complete['summary_sha256'] = sha(self.summary_path)
        save(self.complete_path, complete)
        decision = json.loads(self.decision_paths[0].read_text())
        decision['selected'] = rows[0]['selected']
        save(self.decision_paths[0], decision)
        with self.assertRaisesRegex(ValueError, 'outside the admitted mathematical pool'):
            self.experiment.selection_attachment()
        self.assertFalse((self.experiment.root / 'selection-attachment.json').exists())

    def test_changed_summary_is_rejected_before_an_attachment_is_published(self):
        rows = json.loads(self.summary_path.read_text())
        rows[0]['complete_plan_gain'] = '999999'
        save(self.summary_path, rows)
        with self.assertRaisesRegex(ValueError, 'Frozen selection summary changed'):
            self.experiment.selection_attachment()
        self.assertFalse((self.experiment.root / 'selection-attachment.json').exists())


class RuntimeRevisedAttachmentTests(RuntimeProjectedAttachmentTests):
    """The same domain/resource checks apply with distinct decision/evidence roots."""
    def setUp(self):
        super().setUp()
        from selection.tests.test_selection_evidence import revision_fixture
        self.original_selection = self.experiment.selection
        self.revision_fixture = revision_fixture(self.original_selection.parent, parent=self.original_selection)
        self.experiment.selection = self.revision_fixture['decision']
        self.experiment.config['engine_snapshot_sha256'] = self.revision_fixture['manifest']['engine_snapshot_sha256']
        self.summary_path = self.experiment.selection / 'selection-summary.json'
        self.complete_path = self.experiment.selection / 'selection-complete.json'
        self.decision_paths = [self.experiment.selection / path.relative_to(self.original_selection)
                               for path in self.decision_paths]

    def test_revision_attachment_pins_parent_model_and_new_decisions(self):
        attachment, _, _ = self.experiment.selection_attachment()
        self.assertEqual(attachment['selection_revision']['evidence_root'], str(self.original_selection))
        self.assertEqual(attachment['selection_revision']['decision_root'], str(self.experiment.selection))
        self.assertFalse(attachment['selection_revision']['inherits_runtime_context'])
        pins = attachment['input_sha256']
        self.assertIn(str(self.original_selection / 'estimated/problem.json'), pins)
        self.assertIn(str(self.experiment.selection / 'selection-revision.json'), pins)
        self.assertTrue(all(str(path) in pins for path in self.decision_paths))
        self.assertFalse((self.experiment.selection / 'generation-complete.json').exists())

    def test_changed_revision_linkage_is_rejected_before_publishing_attachment(self):
        completion = json.loads(self.complete_path.read_text())
        completion['selection_revision_sha256'] = '0' * 64
        save(self.complete_path, completion)
        with self.assertRaisesRegex(ValueError, 'does not bind this revision'):
            self.experiment.selection_attachment()
        self.assertFalse((self.experiment.root / 'selection-attachment.json').exists())

    def test_changed_summary_is_rejected_before_an_attachment_is_published(self):
        rows = json.loads(self.summary_path.read_text())
        rows[0]['complete_plan_gain'] = '999999'
        save(self.summary_path, rows)
        with self.assertRaisesRegex(ValueError, 'selection summary changed'):
            self.experiment.selection_attachment()
        self.assertFalse((self.experiment.root / 'selection-attachment.json').exists())


class ProducerRuntimeAuditTests(unittest.TestCase):
    def setUp(self):
        self.commands = ['MATCH ()-[k:K]->() SET k.w = 1.0', 'MATCH ()-[k:K]->() SET k.w = 2.0']
        self.query = dict(id='original', cypher='MATCH ()-[k:K]->() RETURN k.w', ordered=False,
                          online_commands=self.commands)
        self.raw = dict(complete=True, process_status=0, queries=[dict(id='original', ok=True,
            cost_scope='sequential_complete_request',
            online_commands_sha256=hashlib.sha256(json.dumps(self.commands, separators=(',', ':')).encode()).hexdigest(),
            columns=['k.w'], types=['DOUBLE'], rows=[[2.0]], samples=[dict(ok=True, phase=phase, elapsed_ms=i,
                row_count=1, result_sha256='a' * 64, schema_sha256='b' * 64)
                for i, phase in enumerate(['warmup', 'timed', 'timed', 'timed'])])])

    def diagnostic(self, selected=False):
        query = dict(id=hashlib.sha256(self.commands[0].encode()).hexdigest(), cypher=self.commands[0],
                     allow_property_updates=True)
        candidates = [dict(id='v', registered=True, index_entries=['fill_v'])] if selected else []
        setter = dict(type='SET_PROPERTY', input_rows=2, local_work=10)
        row = dict(id=query['id'], planned=True, has_property_updates=True, output_contract_preserved=True,
            logical_plan_stage='execution_preparation', candidate_ids=['v'] if selected else [],
            automatic_rewrite_success=selected, execution_cost=dict(operators=[setter]),
            baseline_execution_cost=dict(operators=[setter]))
        if selected:
            row['property_update_read_prefix_proof'] = dict(version=1, set_items=1,
                catalog_maintenance_independent=True, identity_rule='same_physical_relationship_one_write_per_group',
                source_query='RETURN 1', source_query_sha256=hashlib.sha256(b'RETURN 1').hexdigest(),
                index_name='fill_v', used_native_entries=['fill_v'])
        else:
            row['failure_stage'] = 'no_index_read'
        job = dict(stats_path='/owned/stats.json', candidates=[dict(id=c['id']) for c in candidates], queries=[query])
        raw = dict(complete=True, compile_only=True, executes_queries=False, executes_fills=False,
            opens_database=False, simulates_ready=True, stats_path=job['stats_path'],
            catalog_candidate_ids=[c['id'] for c in candidates], candidates=candidates, queries=[row])
        return job, raw

    def test_successful_original_statements_are_counted_without_inventing_rows(self):
        result = validate_timing(self.raw, self.query)
        audit = result['producer_execution_audit']
        self.assertEqual(audit['successful_statement_executions'], 8)
        self.assertEqual([row['position'] for row in audit['commands']], [0, 1])
        self.assertEqual([row['original_command_sha256'] for row in audit['commands']],
                         [hashlib.sha256(command.encode()).hexdigest() for command in self.commands])
        self.assertTrue(all(row['physical_updated_rows'] is None for row in audit['commands']))

    def test_changed_order_or_failed_sample_cannot_attest_execution(self):
        changed = {**self.query, 'online_commands': list(reversed(self.commands))}
        with self.assertRaisesRegex(ValueError, 'every original SET'):
            validate_timing(self.raw, changed)
        self.raw['queries'][0]['samples'][2]['ok'] = False
        with self.assertRaises(ValueError):
            validate_timing(self.raw, self.query)

    def test_original_plan_is_a_valid_independent_winner(self):
        job, raw = self.diagnostic()
        result = validate_producer_diagnostics(raw, job)
        self.assertEqual(result[job['queries'][0]['id']]['candidate_ids'], [])
        self.assertIsNone(result[job['queries'][0]['id']]['physical_updated_rows'])

    def test_recipe_winner_requires_the_actual_set_and_owned_source_proof(self):
        job, raw = self.diagnostic(selected=True)
        self.assertEqual(len(validate_producer_diagnostics(raw, job)), 1)
        for mutation in ('omitted_set', 'changed_source', 'unowned_fill', 'unregistered', 'command_change'):
            with self.subTest(mutation=mutation):
                altered, altered_job = copy.deepcopy(raw), copy.deepcopy(job)
                row = altered['queries'][0]
                if mutation == 'omitted_set':
                    row['execution_cost']['operators'] = []
                elif mutation == 'changed_source':
                    row['property_update_read_prefix_proof']['source_query'] = 'RETURN 2'
                elif mutation == 'unowned_fill':
                    row['property_update_read_prefix_proof']['index_name'] = 'not_selected'
                elif mutation == 'unregistered':
                    altered['candidates'][0]['registered'] = False
                else:
                    altered_job['queries'][0]['cypher'] += ' '
                with self.assertRaises(ValueError):
                    validate_producer_diagnostics(altered, altered_job)

    def test_diagnostic_input_keeps_only_selected_fills_and_deduplicates_compilation(self):
        build = dict(commands=['CREATE REL TABLE V', 'FILL V(x) FROM (RETURN 1, 2, 3)'], branches=[dict(
            target='V', value_columns=['x'], presence_column=None, ddl=['CREATE REL TABLE V'])])
        requests = [dict(request=self.query), dict(request=self.query)]
        result = producer_diagnostic_input(requests, {'v': build, 'unused': {}}, ['v'], Path('/stats'))
        self.assertEqual(len(result['queries']), 2)
        self.assertEqual([query['cypher'] for query in result['queries']], self.commands)
        self.assertEqual([candidate['id'] for candidate in result['candidates']], ['v'])
        self.assertEqual(result['candidates'][0]['relations'], ['V'])
        self.assertNotIn('database', result)

    def test_sampler_runs_diagnostics_only_after_unchanged_timed_requests(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            experiment = Experiment.__new__(Experiment)
            experiment.requests = [dict(count=1, request=self.query)]
            experiment.runner = folder / 'runner'
            experiment.args = SimpleNamespace(max_rows=100, query_timeout=10)
            experiment.limits, experiment.config = {}, {}
            experiment.runtime_guard = lambda: None
            events = []
            def batch(database, queries, path, **kwargs):
                if kwargs.get('prepare_only'):
                    events.append('consumer_prepare')
                    return dict(queries=[dict(id='original')])
                events.append('timing')
                self.assertEqual(queries, [self.query])
                return self.raw
            def diagnosis(database, path, builds, selected, rows):
                events.append('producer_prepare')
                path.mkdir()
                (path / 'completed.json').write_text('{}')
                return dict(queries={hashlib.sha256(command.encode()).hexdigest(): {} for command in self.commands},
                            evidence_sha256={})
            experiment.batch, experiment.producer_diagnostics = batch, diagnosis
            with patch('selection.ldbc_runtime_experiment.collect_read_jobs', return_value={}), \
                    patch('selection.ldbc_runtime_experiment.database_snapshot', return_value=[]), \
                    patch('selection.ldbc_runtime_experiment.require_snapshot'), \
                    patch('selection.ldbc_runtime_experiment.checked_plan', return_value={}):
                result = experiment.sampling(folder / 'database', folder, {}, None, builds={}, selected=[])
            self.assertEqual(events, ['consumer_prepare', 'timing', 'producer_prepare'])
            self.assertEqual(result['producer_diagnostic_business_executions'], 0)
            self.assertEqual(result['queries']['original']['online_commands'], self.commands)

    def test_timing_cannot_inherit_diagnostic_serialization(self):
        flags = ('NEUG_INDEX_REWRITE_SEARCH_TRACE', 'NEUG_INDEX_REWRITE_PREPARE_PROFILE',
                 'NEUG_PROFILE_INDEX_REWRITE', 'NEUG_INDEX_REWRITE_PROFILE_LABEL', 'NEUG_ANCHORED_DIAGNOSTIC')
        with patch.dict(os.environ, {name: '1' for name in flags}):
            for implicit in (False, True):
                environment = runner_environment(implicit_rewrite=implicit)
                self.assertTrue(all(name not in environment for name in flags))
                self.assertEqual(environment['NEUG_DISABLE_INDEX_REWRITE'], '0' if implicit else '1')


if __name__ == '__main__':
    unittest.main()
