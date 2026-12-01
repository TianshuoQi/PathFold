import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from myscripts.index_cost_preparation import cost_job
from selection.generated_costs import batch_costs, file_hash
from selection.generated_price_reuse import (
    ADDITIONAL_RECORDED_CORE, PRICING_CORE, STORAGE_SOURCE_FILES,
    PriceReuse, read, storage_prices,
)
from selection.select import digest


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2) + '\n')


class GeneratedPriceReuseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.root = self.base / 'original'
        self.source = self.base / 'source'
        self.folder = self.root / 'estimated/batches/0000'
        self.destination = self.base / 'reused/estimated/batches/0000'
        self.schema = self.source / 'catalog/schema.yaml'
        self.stats = self.source / 'catalog/statistics.json'
        write(self.schema, {'schema': {'vertex_types': [], 'edge_types': []}})
        write(self.stats, {'total_vertex_count': 1})
        self.request = dict(schema=str(self.schema), stats_path=str(self.stats),
            queries=[cost_job(dict(id='p', cypher='RETURN 1 AS x', wire_columns=True))],
            catalog_fills=['FILL A(v) FROM (MATCH(a:A) RETURN a.id, COUNT(*));'], checkpoint_every=64)
        self.raw = dict(complete=True, executes_queries=False, uses_fill_rewriter=False,
            implicit_rewrite_disabled=True, executes_fills=False, catalog_fills=self.request['catalog_fills'],
            catalog_definition_source='explicit_catalog_fills', registered_catalog_entries=['fill_a'],
            schema_yaml=self.schema.read_text(), statistics=read(self.stats), stats_path=str(self.stats),
            queries=[dict(id='p', ok=True, logical_plan_stage='execution_preparation',
                execution_cost=dict(model='execution-work-v2', unit='estimated_execution_work',
                    stage='execution_preparation', supported=True, work=12),
                index_rewrite_search=dict(compared=False, alternatives=0, failures=0),
                wire_column_source='GResultSchema_alias_contract', wire_columns=[dict(name='x', type='INT64')])])
        self.costs = batch_costs(self.request['queries'], self.raw, fills=self.request['catalog_fills'])
        write(self.folder / 'input.json', self.request)
        write(self.folder / 'result.json', self.raw)
        write(self.folder / 'costs.json', self.costs)
        self.checkpoint()
        repo = Path(__file__).resolve().parents[2]
        self.manifest = dict(engine_digest='same-engine', pricing='explicit_generated_complete_queries',
            estimator_environment={'NEUG_DISABLE_INDEX_REWRITE': '1', 'NEUG_CARDINALITY_ESTIMATOR': 'selection'}, fill_metadata_registered=True,
            runtime_measurements_used_for_selection=False, rewrite_costs_used_for_selection=False,
            historical_query_prices_used_for_selection=False, explicit_cost_jobs=1, generated_plans=1,
            source_sha256={str(p): file_hash(p) for p in (self.schema, self.stats)},
            implementation_sha256={str(repo / name): file_hash(repo / name)
                for name in PRICING_CORE + ADDITIONAL_RECORDED_CORE})
        self.complete = dict(status='passed', priced_jobs=1, generated_plans=1,
            implicit_rewrite_searches=0, physical_builds=0, executed_queries=0)
        write(self.root / 'manifest.json', self.manifest)
        write(self.root / 'estimate-complete.json', self.complete)

    def checkpoint(self, absolute=False):
        write(self.folder / 'completed.json', dict(request_sha256=digest(self.request),
            engine_digest='same-engine', elapsed_seconds=1.25,
            files_sha256={(str(self.folder / name) if absolute else name): file_hash(self.folder / name)
                          for name in ('result.json', 'costs.json')}))

    def reuse(self):
        return PriceReuse(self.root, 'same-engine')

    def test_read_only_verification_and_idempotent_copy_preserve_evidence(self):
        before = {str(p): (file_hash(p), p.stat().st_mtime_ns) for p in self.base.rglob('*') if p.is_file()}
        reuse = self.reuse()
        costs, evidence = reuse.verify_batch(0, self.request)
        after = {str(p): (file_hash(p), p.stat().st_mtime_ns) for p in self.base.rglob('*') if p.is_file()}
        self.assertEqual(before, after)
        self.assertEqual(costs, self.costs)
        self.assertEqual(evidence['new_metadata_preparations'], 0)
        self.assertFalse(evidence['uses_implicit_rewrite_prices'])
        self.assertFalse(evidence['uses_runtime_timings'])
        self.assertEqual(reuse.batch(0, self.request, self.destination), costs)
        self.assertEqual(read(self.destination / 'reuse.json'), evidence)
        self.assertEqual(reuse.batch(0, self.request, self.destination), costs)
        for name, expected in evidence['files_sha256'].items():
            self.assertEqual(file_hash(self.destination / name), expected)

    def test_lsqb_estimator_identity_and_absolute_checkpoint_paths(self):
        manifest = copy.deepcopy(self.manifest)
        manifest.update(pricing='generated_explicit_complete_plan_no_implicit_rewrite_search',
            estimator_engine_digest='same-engine', engine_digest='different-validator-engine',
            estimation_environment={'NEUG_DISABLE_INDEX_REWRITE': '1', 'NEUG_CARDINALITY_ESTIMATOR': 'selection'},
            query_latencies_used_for_selection=False, fill_source_metadata_registered=True)
        write(self.root / 'manifest.json', manifest)
        self.checkpoint(absolute=True)
        self.assertEqual(self.reuse().verify_batch(0, self.request)[0], self.costs)

    def test_run_contract_rejects_wrong_engine_runtime_rewrite_and_partial_prices(self):
        changes = [dict(engine_digest='another-engine'), dict(pricing='implicit_catalog_costs'),
            dict(estimator_environment={'NEUG_DISABLE_INDEX_REWRITE': '0'}),
            dict(estimator_environment={'NEUG_DISABLE_INDEX_REWRITE': '1', 'NEUG_DISABLE_FUSION': '1'}),
            dict(fill_metadata_registered=False), dict(runtime_measurements_used_for_selection=True),
            dict(rewrite_costs_used_for_selection=True), dict(historical_query_prices_used_for_selection=True),
            dict(query_latencies_used=True), dict(explicit_cost_jobs=2),
            dict(generated_plans=2), dict(independent_price_reuse={'prior_run': 'another-run'})]
        for change in changes:
            with self.subTest(change=change):
                write(self.root / 'manifest.json', {**self.manifest, **change})
                with self.assertRaises(ValueError):
                    self.reuse()
        write(self.root / 'manifest.json', self.manifest)
        for change in (dict(status='running'), dict(implicit_rewrite_searches=1),
                       dict(implicit_rewrite_searches=False), dict(physical_builds=1),
                       dict(executed_queries=1), dict(priced_jobs=0), dict(priced_jobs=True)):
            with self.subTest(change=change):
                write(self.root / 'estimate-complete.json', {**self.complete, **change})
                with self.assertRaises(ValueError):
                    self.reuse()

    def test_recorded_core_changes_and_manifest_changes_after_construction_are_rejected(self):
        for name in (PRICING_CORE[0], ADDITIONAL_RECORDED_CORE[0]):
            manifest = copy.deepcopy(self.manifest)
            path = str(Path(__file__).resolve().parents[2] / name)
            manifest['implementation_sha256'][path] = 'wrong'
            write(self.root / 'manifest.json', manifest)
            with self.assertRaisesRegex(ValueError, 'implementation changed'):
                self.reuse()
        write(self.root / 'manifest.json', self.manifest)
        reuse = self.reuse()
        write(self.root / 'manifest.json', {**self.manifest, 'extra': 'changed'})
        with self.assertRaisesRegex(ValueError, 'manifest'):
            reuse.verify_batch(0, self.request)

    def test_unrecorded_auxiliary_is_explicitly_not_claimed_as_historical_core(self):
        manifest = copy.deepcopy(self.manifest)
        repo = Path(__file__).resolve().parents[2]
        for name in ADDITIONAL_RECORDED_CORE:
            del manifest['implementation_sha256'][str(repo / name)]
        write(self.root / 'manifest.json', manifest)
        reuse = self.reuse()
        self.assertEqual(set(reuse.provenance['pricing_core_sha256']),
                         {str(repo / name) for name in PRICING_CORE})
        self.assertEqual(reuse.verify_batch(0, self.request)[0], self.costs)

    def test_exact_request_text_fills_parameters_and_flags_are_required(self):
        mutations = [lambda r: r['queries'][0].update(cypher='RETURN 2 AS x'),
            lambda r: r['queries'][0].update(bound_parameter_types={'p': 'INT64'}),
            lambda r: r['queries'][0].update(execution_plan=False),
            lambda r: r['catalog_fills'].append('FILL B(v) FROM (RETURN 0);'),
            lambda r: r.update(database_path='/not/metadata'),
            lambda r: r.update(checkpoint_every=True), lambda r: r.update(schema='relative.yaml')]
        reuse = self.reuse()
        for change in mutations:
            r = copy.deepcopy(self.request)
            change(r)
            with self.subTest(request=r), self.assertRaises(ValueError):
                reuse.verify_batch(0, r)
        for number in (True, -1, '../other'):
            with self.assertRaises(ValueError):
                reuse.verify_batch(number, self.request)

    def test_schema_or_statistics_replaced_at_same_path_invalidates_reuse(self):
        reuse = self.reuse()
        for path in (self.schema, self.stats):
            old = path.read_bytes()
            path.write_bytes(old + b' ')
            with self.assertRaisesRegex(ValueError, 'metadata changed'):
                reuse.verify_batch(0, self.request)
            path.write_bytes(old)

    def test_corrupted_raw_or_cost_file_does_not_create_destination(self):
        reuse = self.reuse()
        for name in ('result.json', 'costs.json'):
            path = self.folder / name
            old = path.read_bytes()
            path.write_bytes(old + b' ')
            with self.assertRaisesRegex(ValueError, 'raw price evidence changed'):
                reuse.batch(0, self.request, self.destination)
            self.assertFalse(self.destination.exists())
            path.write_bytes(old)

    def test_rehashed_but_invalid_raw_evidence_is_revalidated(self):
        mutations = [lambda r: r.update(executes_queries=True), lambda r: r.update(executes_fills=True),
            lambda r: r.update(uses_fill_rewriter=True), lambda r: r.update(implicit_rewrite_disabled=False),
            lambda r: r.update(database_path='/database'), lambda r: r.update(catalog_fills=[]),
            lambda r: r.update(registered_catalog_entries=[]), lambda r: r.update(complete=False),
            lambda r: r.update(statistics={'total_vertex_count': 999}),
            lambda r: r.update(schema_yaml='different: schema'),
            lambda r: r.update(catalog_definition_source='implicit_discovery'),
            lambda r: r['queries'][0]['index_rewrite_search'].update(compared=True),
            lambda r: r['queries'][0]['index_rewrite_search'].update(alternatives=1),
            lambda r: r['queries'][0].update(logical_plan_stage='before_optimizer'),
            lambda r: r['queries'][0]['execution_cost'].update(work=1.5),
            lambda r: r['queries'][0]['execution_cost'].update(work=True),
            lambda r: r['queries'][0]['execution_cost'].update(work=2**64),
            lambda r: r['queries'][0]['execution_cost'].update(unit='milliseconds')]
        reuse = self.reuse()
        for change in mutations:
            raw = copy.deepcopy(self.raw)
            change(raw)
            write(self.folder / 'result.json', raw)
            self.checkpoint()
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                reuse.verify_batch(0, self.request)

    def test_cost_record_mismatch_and_ambiguous_checkpoint_hash_are_rejected(self):
        costs = copy.deepcopy(self.costs)
        costs['p']['work'] += 1
        write(self.folder / 'costs.json', costs)
        self.checkpoint()
        with self.assertRaisesRegex(ValueError, 'costs disagree'):
            self.reuse().verify_batch(0, self.request)
        write(self.folder / 'costs.json', self.costs)
        self.checkpoint()
        checkpoint = read(self.folder / 'completed.json')
        checkpoint['files_sha256'][str(self.folder / 'result.json')] = 'conflicting'
        write(self.folder / 'completed.json', checkpoint)
        with self.assertRaisesRegex(ValueError, 'ambiguous'):
            self.reuse().verify_batch(0, self.request)

    def test_schema_identity_does_not_treat_boolean_as_integer(self):
        schema = read(self.schema)
        schema['schema']['vertex_types'] = [{'type_id': 0, 'type_name': 'A'}]
        write(self.schema, schema)
        self.manifest['source_sha256'][str(self.schema)] = file_hash(self.schema)
        write(self.root / 'manifest.json', self.manifest)
        schema['schema']['vertex_types'][0]['type_id'] = False
        raw = copy.deepcopy(self.raw)
        raw['schema_yaml'] = json.dumps(schema)
        write(self.folder / 'result.json', raw)
        self.checkpoint()
        with self.assertRaisesRegex(ValueError, 'different schema metadata'):
            self.reuse().verify_batch(0, self.request)

    def test_truncated_missing_and_nonfinite_evidence_is_rejected(self):
        reuse = self.reuse()
        for data in ('{"p":', '{"p":NaN}', '{"p":1,"p":2}'):
            (self.folder / 'costs.json').write_text(data)
            self.checkpoint()
            with self.assertRaises(ValueError):
                reuse.verify_batch(0, self.request)
        (self.folder / 'completed.json').unlink()
        with self.assertRaises(FileNotFoundError):
            reuse.verify_batch(0, self.request)

    def test_failed_partial_copy_is_resumable_without_repreparing(self):
        reuse = self.reuse()
        real_copy = reuse._copy_evidence
        def fail_costs(source, target, expected):
            if target.name == 'costs.json':
                raise OSError('simulated interruption')
            return real_copy(source, target, expected)
        with mock.patch.object(reuse, '_copy_evidence', side_effect=fail_costs):
            with self.assertRaisesRegex(OSError, 'interruption'):
                reuse.batch(0, self.request, self.destination)
        self.assertTrue((self.destination / 'result.json').exists())
        self.assertFalse((self.destination / 'costs.json').exists())
        self.assertFalse((self.destination / 'reuse.json').exists())
        self.assertEqual(reuse.batch(0, self.request, self.destination), self.costs)

    def test_failed_marker_publication_is_resumable(self):
        reuse = self.reuse()
        real_copy = reuse._copy_evidence
        def fail_marker(source, target, expected):
            if target.name == 'reuse.json':
                raise OSError('marker interrupted')
            return real_copy(source, target, expected)
        with mock.patch.object(reuse, '_copy_evidence', side_effect=fail_marker):
            with self.assertRaises(OSError):
                reuse.batch(0, self.request, self.destination)
        self.assertTrue((self.destination / 'result.json').exists())
        self.assertTrue((self.destination / 'costs.json').exists())
        self.assertFalse((self.destination / 'reuse.json').exists())
        self.assertEqual(reuse.batch(0, self.request, self.destination), self.costs)
        self.assertFalse(list(self.destination.glob('.reuse-*')))

    def test_corrupt_existing_destination_is_not_overwritten(self):
        reuse = self.reuse()
        write(self.destination / 'costs.json', {'corrupt': True})
        old = (self.destination / 'costs.json').read_bytes()
        with self.assertRaisesRegex(ValueError, 'Refusing to replace'):
            reuse.batch(0, self.request, self.destination)
        self.assertEqual((self.destination / 'costs.json').read_bytes(), old)
        self.assertFalse((self.destination / 'result.json').exists())
        self.assertFalse((self.destination / 'reuse.json').exists())

    def test_bad_copy_hash_never_publishes_partial_bytes(self):
        reuse = self.reuse()
        with mock.patch('selection.generated_price_reuse.shutil.copyfileobj',
                        side_effect=lambda source, target: target.write(b'truncated')):
            with self.assertRaisesRegex(ValueError, 'Copied price evidence changed'):
                reuse.batch(0, self.request, self.destination)
        self.assertFalse((self.destination / 'result.json').exists())
        self.assertFalse((self.destination / 'reuse.json').exists())
        self.assertFalse(list(self.destination.glob('.reuse-*')))

    def test_source_mutation_during_verification_is_rejected(self):
        reuse = self.reuse()
        actual = batch_costs
        def changed_source(*args, **kwargs):
            result = actual(*args, **kwargs)
            self.stats.write_text('{}')
            return result
        with mock.patch('selection.generated_price_reuse.batch_costs', side_effect=changed_source):
            with self.assertRaisesRegex(ValueError, 'metadata changed'):
                reuse.batch(0, self.request, self.destination)
        self.assertFalse(self.destination.exists())

    def test_destination_input_marker_symlink_and_prior_run_are_protected(self):
        reuse = self.reuse()
        with self.assertRaisesRegex(ValueError, 'immutable prior run'):
            reuse.batch(0, self.request, self.folder)
        self.destination.mkdir(parents=True)
        (self.destination / 'result.json').symlink_to(self.folder / 'result.json')
        with self.assertRaises(ValueError):
            reuse.batch(0, self.request, self.destination)
        (self.destination / 'result.json').unlink()
        write(self.destination / 'input.json', {'wrong': 'request'})
        with self.assertRaisesRegex(ValueError, 'another input'):
            reuse.batch(0, self.request, self.destination)
        write(self.destination / 'input.json', self.request)
        write(self.destination / 'reuse.json', {'wrong': 'provenance'})
        with self.assertRaisesRegex(ValueError, 'different provenance'):
            reuse.batch(0, self.request, self.destination)

    def storage_fixture(self):
        values = {'I-a': {'unit': 'bytes', 'value': 123}}
        for name in STORAGE_SOURCE_FILES:
            path = self.source / name
            if not path.exists():
                write(path, {'source': name})
        write(self.source / 'catalog/completed.json', {'storage': values})
        implementation = Path(__file__).resolve().parents[1] / 'generated_price_reuse.py'
        provenance = dict(source_root=str(self.source),
            source_sha256={str(self.source / name): file_hash(self.source / name) for name in STORAGE_SOURCE_FILES},
            implementation_sha256={str(implementation): file_hash(implementation)},
            uses_measured_candidate_rows=False, uses_measured_candidate_space=False, uses_runtime_timings=False,
            changes_query_cost_cardinality=False, executes_queries=False,
            physical_builds=0, metadata_preparations=0, metadata_reserve_bytes=16384)
        document = dict(format_version=1, storage=values, provenance=provenance)
        path = self.base / 'storage-override.json'
        write(path, document)
        return path, document

    def test_exact_storage_pool_and_positive_integer_bytes(self):
        path, document = self.storage_fixture()
        self.assertEqual(storage_prices(self.source, None, ['I-a']), document['storage'])
        self.assertEqual(storage_prices(self.source, path, ['I-a']), document['storage'])
        for ids in ([], ['I-a', 'I-b'], ['I-a', 'I-a']):
            with self.assertRaises(ValueError):
                storage_prices(self.source, path, ids)
        for value in (0, -1, True, 1.5, '123'):
            changed = copy.deepcopy(document)
            changed['storage']['I-a']['value'] = value
            write(path, changed)
            with self.assertRaises(ValueError):
                storage_prices(self.source, path, ['I-a'])

    def test_storage_override_requires_pure_metadata_provenance_and_source_identity(self):
        path, document = self.storage_fixture()
        changes = [dict(source_root=str(self.base / 'other')), dict(metadata_reserve_bytes=True),
            dict(uses_measured_candidate_rows=True), dict(uses_measured_candidate_space=True),
            dict(uses_runtime_timings=True), dict(changes_query_cost_cardinality=True),
            dict(executes_queries=True), dict(physical_builds=1), dict(metadata_preparations=1),
            dict(physical_builds=False), dict(source_sha256={}), dict(implementation_sha256={})]
        for change in changes:
            changed = copy.deepcopy(document)
            changed['provenance'].update(change)
            write(path, changed)
            with self.subTest(change=change), self.assertRaises(ValueError):
                storage_prices(self.source, path, ['I-a'])
        write(path, document)
        self.stats.write_text('{}')
        with self.assertRaisesRegex(ValueError, 'Storage source provenance changed'):
            storage_prices(self.source, path, ['I-a'])


if __name__ == '__main__':
    unittest.main()
