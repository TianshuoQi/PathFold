"""Complete-model selector revisions retain price and runtime evidence domains."""
import copy
import hashlib
import json
from pathlib import Path
import shutil
import tempfile
import unittest

from selection.select import METHODS, digest, save
from selection.selection_evidence import (
    DECLARATIONS, PARENT_FILES, REVISION_FILE, SELECTOR_MODULES, VERSION,
    resolve_selection_evidence,
)


def read(path):
    return json.loads(Path(path).read_text())


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def revision_fixture(base, *, parent=None):
    """Small metadata-only evidence, optionally around the runtime test model."""
    base = Path(base).resolve()
    parent = parent or base / 'parent'
    decision = base / 'revision'
    original = base / 'original-code'
    selector = base / 'revised-code'
    archive = base / 'archive'
    for name in SELECTOR_MODULES + ('selection/generated_costs.py',):
        for root, content in ((original, '# original ' + name), (selector, '# selector ' + name)):
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content + '\n')
    source = parent / 'source'
    manifest_path = parent / 'experiment-manifest.json'
    manifest = read(manifest_path) if manifest_path.exists() else {}
    model_path = parent / 'estimated/problem.json'
    if not model_path.exists():
        save(model_path, dict(model='query_rewrite_cost', budget_bytes=7,
            candidates=[dict(id='a', size_bytes=1)], queries=[], execution_policy={}))
    enumeration_path = source / 'plans' / (
        'selection-enumeration.json' if manifest.get('complete_plan_candidate_gate') else 'native-enumeration.json')
    if not enumeration_path.exists():
        save(enumeration_path, dict(candidates=[dict(id='a')]))
    input_path = base / 'input.json'
    engine_path = base / 'engine/snapshot.json'
    save(input_path, dict(query='RETURN 1'))
    save(engine_path, dict(status='passed'))
    implementation = {str(original / name): sha(original / name)
                      for name in SELECTOR_MODULES + ('selection/generated_costs.py',)}
    manifest.update(engine_snapshot_sha256=sha(engine_path), methods=METHODS,
        budgets_bytes=manifest.get('budgets_bytes', [7]), exact_timeout_seconds=3600,
        runtime_measurements_used_for_selection=False, implicit_rewriter_used_for_selection=False,
        implementation_sha256=implementation)
    manifest['input_sha256'] = dict(manifest.get('input_sha256', {}), **{
        str(input_path): sha(input_path), str(engine_path): sha(engine_path)})
    save(manifest_path, manifest)
    generation_path = parent / 'generation-complete.json'
    generation = read(generation_path) if generation_path.exists() else {}
    generation.update(status='generated_pending_independent_pricing')
    generation['artifact_sha256'] = dict(generation.get('artifact_sha256', {}),
        **{str(enumeration_path): sha(enumeration_path)})
    save(generation_path, generation)
    prep = parent / 'estimated/completed-preparation.json'
    save(prep, dict(unpriced_pipeline_queries=[], missing_baselines=[]))
    save(parent / 'estimated/costs.json', {'baseline:q': {'work': 1}})
    estimate_path = parent / 'estimate-complete.json'
    save(estimate_path, dict(status='passed', priced_jobs=1, implicit_rewrite_searches=0,
        query_executions=0, physical_builds=0, problem_sha256=sha(model_path),
        completed_preparation_sha256=sha(prep)))
    save(parent / 'estimated/manifest.json', dict(catalog_source_metadata_only=True,
        executes_database_queries=False, query_timings_used=False, rewrite_costs_used=False,
        implicit_rewrite_searches=0, input_sha256={str(enumeration_path): sha(enumeration_path)},
        implementation_sha256={str(original / 'selection/generated_costs.py'):
                               sha(original / 'selection/generated_costs.py')}))
    parameters = dict(problem_sha256=digest(read(model_path)), budgets=manifest['budgets_bytes'],
        methods=sorted(METHODS), workers=1, time_limit='3600', max_heuristic_evaluations=100000,
        enumeration_sha256=digest(read(enumeration_path)), universe_mapping='exact',
        model='query_rewrite_cost', branch_and_bound_nodes=0)
    save(parent / 'selections/selection-session.json', parameters)
    attempts = {}
    for stage in ('generate', 'estimate'):
        log = base / ('parent-' + stage + '.log')
        log.write_text(stage + ' completed\n')
        attempt = base / ('parent-' + stage + '-attempt.json')
        save(attempt, dict(stage=stage, status='passed', exit_code=0,
            engine_snapshot_sha256=manifest['engine_snapshot_sha256'], log=str(log), log_sha256=sha(log)))
        attempts[stage] = str(attempt)
    files = []
    for name in SELECTOR_MODULES + ('selection/generated_costs.py',):
        target = archive / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(original / name, target)
        files.append(dict(original_path=str(original / name), relative_path=name,
                          snapshot_path=str(target), sha256=sha(target)))
    snapshot_path = archive / 'snapshot.json'
    save(snapshot_path, dict(version='archived_completed_pricing_implementation_v1', status='passed',
        origin_manifest=str(manifest_path), origin_manifest_sha256=sha(manifest_path),
        origin_estimate_complete=str(estimate_path), origin_estimate_complete_sha256=sha(estimate_path),
        archived_after_completed_pricing=True, all_original_files_match_completed_manifest=True, files=files))
    pinned = [parent / name for name in PARENT_FILES] + [snapshot_path] + [Path(p) for p in attempts.values()]
    revision = dict(version=VERSION, stage='selection_only', parent_root=str(parent),
        parent_evidence_sha256={str(path): sha(path) for path in pinned},
        parent_stage_attempts=attempts, parent_implementation_snapshot=str(snapshot_path),
        selector_repository=str(selector), selector_commit='a' * 40,
        selector_implementation_sha256={str(selector / name): sha(selector / name) for name in SELECTOR_MODULES},
        selection_parameters=parameters, declarations=copy.deepcopy(DECLARATIONS))
    save(decision / REVISION_FILE, revision)
    shutil.copytree(parent / 'selections', decision / 'selections')
    if (parent / 'selection-summary.json').exists():
        shutil.copyfile(parent / 'selection-summary.json', decision / 'selection-summary.json')
    else:
        save(decision / 'selection-summary.json', [dict(budget_bytes=b, method=m)
            for b in manifest['budgets_bytes'] for m in METHODS.values()])
    save(decision / 'selection-complete.json', dict(status='passed',
        selection_revision_sha256=sha(decision / REVISION_FILE), problem_sha256=sha(model_path),
        query_timings_used_for_selection=False,
        method_budget_cases=len(manifest['budgets_bytes']) * len(METHODS),
        summary_sha256=sha(decision / 'selection-summary.json')))
    save(decision / 'selection-attempt.json', dict(stage='select', status='passed', exit_code=0,
        selection_revision_sha256=sha(decision / REVISION_FILE), problem_sha256=sha(model_path),
        selector_commit=revision['selector_commit']))
    return dict(parent=parent, decision=decision, revision=revision, original=original,
                selector=selector, archive=archive, snapshot=snapshot_path, model=model_path,
                enumeration=enumeration_path, manifest=manifest, parameters=parameters)


class SelectionEvidenceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.fixture = revision_fixture(Path(temporary.name))
        self.parent = self.fixture['parent']
        self.root = self.fixture['decision']

    def revision(self):
        return read(self.root / REVISION_FILE)

    def repin(self, path):
        revision = self.revision()
        revision['parent_evidence_sha256'][str(path)] = sha(path)
        save(self.root / REVISION_FILE, revision)

    def resolve(self, complete=False):
        return resolve_selection_evidence(self.root, require_selection_complete=complete)

    def test_complete_revision_separates_evidence_and_decisions(self):
        result = self.resolve(True)
        self.assertEqual(result['decision_root'], self.root)
        self.assertEqual(result['evidence_root'], self.parent)
        self.assertEqual(result['source_root'], self.parent / 'source')
        self.assertEqual(result['problem_path'], self.fixture['model'])
        self.assertIn(str(self.root / REVISION_FILE), result['evidence_sha256'])
        self.assertIn(str(self.parent / 'estimated/costs.json'), result['evidence_sha256'])
        self.assertFalse((self.root / 'generation-complete.json').exists())
        self.assertFalse((self.root / 'estimated').exists())

    def test_legacy_keeps_old_validation_scope(self):
        # Legacy consumers perform their existing validation; no new phase or
        # archive requirements are imposed merely by resolving ordinary paths.
        (self.parent / 'estimate-complete.json').unlink()
        result = resolve_selection_evidence(self.parent, require_selection_complete=True)
        self.assertEqual(result['decision_root'], result['evidence_root'])
        self.assertIsNone(result['revision'])
        self.assertEqual(result['evidence_sha256'], {})

    def test_incomplete_original_price_phase_is_rejected_even_if_repinned(self):
        path = self.parent / 'estimate-complete.json'
        document = read(path)
        document['status'] = 'running'
        save(path, document)
        self.repin(path)
        with self.assertRaisesRegex(ValueError, 'pricing is incomplete'):
            self.resolve()

    def test_model_drift_cannot_pass_completed_price_hash(self):
        path = self.fixture['model']
        document = read(path)
        document['candidates'].append(dict(id='unexpected', size_bytes=0))
        save(path, document)
        self.repin(path)
        with self.assertRaisesRegex(ValueError, 'model or preparation hash differs'):
            self.resolve()

    def test_price_and_generation_input_drift_are_rejected(self):
        for path in (self.parent / 'estimated/costs.json', self.fixture['enumeration']):
            with self.subTest(path=path):
                old = path.read_bytes()
                path.write_text('{"changed": true}\n')
                with self.assertRaisesRegex(ValueError, 'changed'):
                    self.resolve()
                path.write_bytes(old)

    def test_changed_admitted_domain_cannot_reuse_the_original_session(self):
        path = self.fixture['enumeration']
        save(path, dict(candidates=[dict(id='another-domain')]))
        for document_path, field in ((self.parent / 'generation-complete.json', 'artifact_sha256'),
                                     (self.parent / 'estimated/manifest.json', 'input_sha256')):
            document = read(document_path)
            document[field][str(path)] = sha(path)
            save(document_path, document)
            self.repin(document_path)
        with self.assertRaisesRegex(ValueError, 'different admitted candidate domain'):
            self.resolve()

    def test_original_completed_price_zero_flags_are_strict_integers(self):
        path = self.parent / 'estimate-complete.json'
        document = read(path)
        document['query_executions'] = False
        save(path, document)
        self.repin(path)
        with self.assertRaisesRegex(ValueError, 'without query or FILL execution'):
            self.resolve()

    def test_bool_zero_declaration_is_not_an_integer_zero(self):
        original = self.revision()
        for field, value in [('new_query_prices', False), ('new_metadata_preparations', 0.0),
                             ('uses_runtime_measurements', 0), ('reuses_complete_parent_model', 1)]:
            with self.subTest(field=field):
                changed = copy.deepcopy(original)
                changed['declarations'][field] = value
                save(self.root / REVISION_FILE, changed)
                with self.assertRaisesRegex(ValueError, 'declarations'):
                    self.resolve()
        save(self.root / REVISION_FILE, original)

    def test_original_phase_requires_passed_exit_zero_and_matching_engine(self):
        path = Path(self.revision()['parent_stage_attempts']['estimate'])
        original = read(path)
        for field, value in [('status', 'running'), ('exit_code', False),
                             ('exit_code', 1), ('engine_snapshot_sha256', 'b' * 64)]:
            with self.subTest(field=field, value=value):
                save(path, dict(original, **{field: value}))
                self.repin(path)
                with self.assertRaisesRegex(ValueError, 'did not complete'):
                    self.resolve()
        save(path, original)

    def test_revision_cannot_change_budget_methods_or_search_parameters(self):
        original = self.revision()
        changes = [('budgets', [6]), ('methods', ['greedy']), ('workers', 2),
                   ('max_heuristic_evaluations', 1), ('time_limit', '7200'),
                   ('universe_mapping', 'native-suffix')]
        for key, value in changes:
            with self.subTest(key=key):
                changed = copy.deepcopy(original)
                changed['selection_parameters'][key] = value
                save(self.root / REVISION_FILE, changed)
                with self.assertRaisesRegex(ValueError, 'session parameters'):
                    self.resolve()
        save(self.root / REVISION_FILE, original)

    def test_archived_original_code_survives_legitimate_live_source_changes(self):
        path = self.fixture['original'] / 'selection/optimizer.py'
        path.write_text('# a later implementation\n')
        self.assertEqual(self.resolve(True)['evidence_root'], self.parent)

    def test_archived_bytes_and_original_module_map_must_match(self):
        path = self.fixture['archive'] / 'selection/optimizer.py'
        path.write_text('# changed archive\n')
        with self.assertRaisesRegex(ValueError, 'Archived implementation changed'):
            self.resolve()

    def test_missing_original_archive_module_is_rejected(self):
        path = self.fixture['snapshot']
        snapshot = read(path)
        snapshot['files'].pop()
        save(path, snapshot)
        self.repin(path)
        with self.assertRaisesRegex(ValueError, 'map differs'):
            self.resolve()

    def test_revised_selector_bytes_are_frozen_separately(self):
        path = self.fixture['selector'] / 'selection/optimizer.py'
        path.write_text('# unrecorded selector change\n')
        with self.assertRaisesRegex(ValueError, 'Revised selector implementation changed'):
            self.resolve()

    def test_selection_completion_must_bind_revision_and_parent_model(self):
        path = self.root / 'selection-complete.json'
        original = read(path)
        for key, value in [('selection_revision_sha256', '0' * 64),
                           ('problem_sha256', '0' * 64), ('status', 'running')]:
            with self.subTest(key=key):
                save(path, dict(original, **{key: value}))
                with self.assertRaisesRegex(ValueError, 'does not bind'):
                    self.resolve(True)
        save(path, original)

    def test_revised_session_cannot_use_different_candidate_digest(self):
        path = self.root / 'selections/selection-session.json'
        session = read(path)
        session['enumeration_sha256'] = '0' * 64
        save(path, session)
        with self.assertRaisesRegex(ValueError, 'domain or limits'):
            self.resolve(True)

    def test_summary_drift_is_rejected_before_attachment(self):
        (self.root / 'selection-summary.json').write_text('[]\n')
        with self.assertRaisesRegex(ValueError, 'summary changed'):
            self.resolve(True)

    def test_missing_revision_cannot_silently_become_legacy(self):
        (self.root / REVISION_FILE).unlink()
        with self.assertRaisesRegex(ValueError, 'lost its revision manifest'):
            self.resolve(True)

    def test_failed_new_selection_attempt_cannot_attach_a_completion_marker(self):
        path = self.root / 'selection-attempt.json'
        attempt = read(path)
        attempt.update(status='failed', exit_code=1)
        save(path, attempt)
        with self.assertRaisesRegex(ValueError, 'Revised selection process did not complete'):
            self.resolve(True)

    def test_chained_revisions_and_nested_output_are_rejected(self):
        save(self.parent / REVISION_FILE, {})
        with self.assertRaisesRegex(ValueError, 'not another revision'):
            self.resolve()
        (self.parent / REVISION_FILE).unlink()
        nested = self.parent / 'new-results'
        save(nested / REVISION_FILE, self.revision())
        with self.assertRaisesRegex(ValueError, 'separate from its parent'):
            resolve_selection_evidence(nested)

    def test_duplicate_protocol_keys_are_rejected(self):
        (self.root / REVISION_FILE).write_text('{"version": "x", "version": "y"}')
        with self.assertRaisesRegex(ValueError, 'Duplicate key'):
            self.resolve()


if __name__ == '__main__':
    unittest.main()
