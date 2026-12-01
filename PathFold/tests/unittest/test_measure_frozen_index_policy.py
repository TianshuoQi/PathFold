"""Artifact/fake-runner regression; no database process is launched."""
import copy
import hashlib
from contextlib import ExitStack, redirect_stdout
import io
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from myscripts import measure_frozen_index_policy as module


def requests(n=3, selected=(), online=False):
    return [{'id': 'q-' + str(i), 'shared_query_id': 'q', 'weight': str(i + 1),
             'baseline': {'cypher': 'RETURN 1 AS value', 'online_commands': ['MATCH (n) SET n.w=1'] if online else [],
                          'pipeline_contract': 'full_request'},
             'selected': {'cypher': 'RETURN 1 AS value', 'requires': list(selected),
                          'online_commands': ['MATCH (n) SET n.w=1'] if online else [], 'pipeline_contract': 'full_request'}}
            for i in range(n)]


def policy(n=3, selected=(), online=False):
    return module.compile_policy(selected, {cid: {'commands': ['CREATE INDEX ' + cid]} for cid in selected},
                                 requests(n, selected, online), budget_bytes=100000)


class ContractTests(unittest.TestCase):
    def test_explicit_selection_and_complete_text_preserved_without_old_cost_model(self):
        full = {'unmeasured-winner': {'commands': ['FILL winner() FROM (RETURN 1)']},
                'old-shortlist': {'commands': ['FILL other() FROM (RETURN 1)']}}
        out = module.compile_policy(['unmeasured-winner'], full, requests(selected=['unmeasured-winner']))
        self.assertEqual(out['selected'], ['unmeasured-winner'])
        self.assertEqual(list(out['builds']), ['unmeasured-winner'])
        self.assertEqual(out['requests'][0]['selected']['cypher'], 'RETURN 1 AS value')

    def test_missing_selected_or_build_dependency_rejected(self):
        with self.assertRaisesRegex(ValueError, 'lacks'):
            module.compile_policy(['missing'], {}, requests())
        with self.assertRaisesRegex(ValueError, 'dependency'):
            module.compile_policy(['a'], {'a': {'commands': ['FILL a() FROM (RETURN 1)'], 'requires': ['b']}}, requests())

    def test_topological_build_order_and_cycle(self):
        builds = {'a': {'commands': ['A'], 'requires': ['b']}, 'b': {'commands': ['B']}}
        self.assertEqual(module.compile_policy(['a', 'b'], builds, requests())['build_order'], ['b', 'a'])
        with self.assertRaisesRegex(ValueError, 'violates'):
            module.compile_policy(['a', 'b'], builds, requests(), build_order=['a', 'b'])
        builds['b']['requires'] = ['a']
        with self.assertRaisesRegex(ValueError, 'Cyclic'):
            module.compile_policy(['a', 'b'], builds, requests())

    def test_runtime_parameters_rejected_in_build_and_bound_job(self):
        with self.assertRaisesRegex(ValueError, 'Runtime parameters'):
            module.compile_policy(['a'], {'a': {'commands': ['FILL a() FROM (RETURN $id)']}}, requests())
        rs = requests(); rs[0]['selected']['cypher'] = 'RETURN $id'
        with self.assertRaisesRegex(ValueError, 'placeholders'):
            module.compile_policy([], {}, rs)

    def test_requires_must_be_subset_and_online_requires_complete_contract(self):
        with self.assertRaisesRegex(ValueError, 'unselected'):
            module.compile_policy([], {}, requests(selected=['x']))
        rs = requests(online=True); rs[0]['baseline'].pop('pipeline_contract')
        with self.assertRaisesRegex(ValueError, 'full_request'):
            module.compile_policy([], {}, rs)

    def test_scratch_cannot_hide_an_uncharged_index(self):
        with self.assertRaisesRegex(ValueError, 'scratch'):
            module.compile_policy([], {}, requests(), selected_schema_commands=['ALTER TABLE N ADD idx INT64'])

    def test_full_domain_qualification_provenance_preserved(self):
        p = policy(); p['weight_qualification'] = {'sha256': 'proof'}; p['validation'] = {'weight_domains_qualified': True}
        self.assertEqual(module.validate_policy(p)['weight_qualification'], p['weight_qualification'])

    def test_eliminated_producer_requires_domain_qualification_before_speedup(self):
        p = policy(1, ['a'], online=True)
        p['requests'][0]['selected']['online_commands'] = []
        outcomes = {'q-0': {'status': 'measured', 'baseline_seconds': '10', 'selected_seconds': '1'}}
        report = module.report(p, outcomes, 1)
        self.assertEqual(report['measured_instances'], 1)
        self.assertEqual(report['qualified_measured_instances'], 0)
        self.assertIsNone(report['full_workload_speedup'])
        self.assertIsNone(report['partial_support_speedup'])
        self.assertEqual(module.report(p, outcomes, 1, ['q'])['full_workload_speedup'], '10')


class FakeEngine:
    digest = 'e' * 64
    def __init__(self, runner):
        self.stats = []
    def verify(self, full=False):
        return None


class FakeRuntimeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name); self.source = self.root / 'source'; self.source.mkdir()
        (self.source / 'data').write_text('original')
        self.calls = []; self.fail_ids = set(); self.wrong_types = False
        self.stack = ExitStack(); self.addCleanup(self.stack.close)
        for name, value in [('EngineGuard', FakeEngine), ('clone_owned_database', self.clone),
                            ('normalize_owned_clone', self.normalize), ('allocation_snapshot', self.allocation),
                            ('run_batch', self.batch)]:
            self.stack.enter_context(patch.object(module.runtime, name, value))
        self.stack.enter_context(patch.object(module, 'collect_read_jobs', self.collect))

    def allocation(self, path):
        return {str(p.relative_to(path)): p.stat().st_size for p in Path(path).rglob('*') if p.is_file()}

    def clone(self, source, target, context):
        shutil.copytree(source, target)
        module.dump(Path(target) / '.index-runtime-sandbox', {'source': str(Path(source).resolve()), 'context': context})

    def normalize(self, runner, sandbox, folder, **kwargs):
        (Path(sandbox) / 'layout').write_text('normalized')
        module.dump(Path(folder) / 'baseline-normalization.json', {'complete': True})
        return {'complete': True}

    def batch(self, runner, database, jobs, folder, stem, *, commands=(), runs=1, warmup=0, **kwargs):
        self.calls.append({'database': str(database), 'jobs': copy.deepcopy(jobs), 'commands': list(commands)})
        self.assertEqual(runs, 1); self.assertEqual(warmup, 0)
        database, folder = Path(database), Path(folder)
        for text in commands:
            if text.startswith('ALTER '):
                (database / 'scratch').write_text('s' * 100)
            else:
                (database / ('idx-' + module.fingerprint(text)[:8])).write_text('index')
        result = {'complete': True, 'process_status': 0, 'queries': []}
        for job in jobs:
            if job['id'] in self.fail_ids:
                result = {'complete': False, 'process_status': 'timeout', 'queries': []}; break
            if job.get('online_commands'):
                self.assertNotEqual(database, self.source)
                (database / 'online-state').write_text(job['id'])
            wrong = self.wrong_types and database.name == 'sandbox-db'
            typ = 2 if wrong else 1
            result['queries'].append({'id': job['id'], 'ok': True, 'columns': ['value'], 'types': [typ], 'rows': [[1]],
                'samples': [{'ok': True, 'phase': 'timed', 'elapsed_ms': 10, 'row_count': 1,
                             'result_sha256': 'a' * 64, 'schema_sha256': str(typ) * 64}]})
            if job.get('online_commands'):
                result['queries'][-1].update(cost_scope='sequential_complete_request',
                    online_commands_sha256=hashlib.sha256(json.dumps(job['online_commands'], ensure_ascii=False, separators=(',', ':')).encode()).hexdigest())
        module.dump(folder / (stem + '-input.json'), {'database': str(database), 'queries': jobs, 'commands': list(commands), 'runs': runs, 'warmup': warmup})
        module.dump(folder / (stem + '-output.json'), result)
        return result

    def collect(self, runner, database, entries, folder, **kwargs):
        self.assertEqual(kwargs['batch_size'], 8)
        self.assertTrue(all(not entry['query']['online_commands'] for entry in entries))
        results = {}
        for entry in entries:
            cp = Path(folder) / (entry['stem'] + '-checkpoint.json')
            job = {'database': str(database), 'queries': [entry['query']], 'commands': [],
                   'runs': 1, 'warmup': 0, 'max_rows': kwargs['max_rows'], 'index_rewrite_policy': module.INDEX_REWRITE_POLICY}
            key = module.fingerprint([job, kwargs['timeout'], kwargs['cache_context'], kwargs['guard'].digest])
            if cp.exists():
                cached = module.read(cp); self.assertEqual(cached['key'], key)
                results[entry['stem']] = {**cached['result'], 'checkpoint_reused': True}
            else:
                result = self.batch(runner, database, [entry['query']], folder, entry['stem'], runs=1, warmup=0)
                module.dump(cp, {'key': key, 'result': result}); results[entry['stem']] = result
        return results

    def run_cli(self, p, name, *extra):
        path = self.root / (name + '-policy.json'); module.dump(path, p)
        with redirect_stdout(io.StringIO()):
            return module.main(['--policy', str(path), '--database', str(self.source),
                                '--output', str(self.root / name), '--runner', str(self.root / 'fake-runner'), *extra])

    def read_count(self):
        return sum(len(call['jobs']) for call in self.calls)

    def test_build_only_then_resume_does_not_rebuild(self):
        p = policy(selected=['a'])
        self.assertEqual(self.run_cli(p, 'run', '--build-only'), 0)
        count = len([c for c in self.calls if c['commands']])
        self.assertEqual(self.run_cli(p, 'run', '--resume'), 0)
        self.assertEqual(len([c for c in self.calls if c['commands']]), count)
        self.assertEqual(self.read_count(), 6)
        self.assertEqual(module.read(self.root / 'run/report.json')['measured_instances'], 3)

    def test_empty_policy_runs_once_and_pilot_resume_appends_without_repeating(self):
        p = policy()
        self.assertEqual(self.run_cli(p, 'zero', '--limit-requests', '1'), 0)
        self.assertEqual(self.read_count(), 1)
        self.assertEqual(module.read(self.root / 'zero/report.json')['full_workload_speedup'], None)
        self.assertEqual(self.run_cli(p, 'zero', '--resume'), 0)
        self.assertEqual(self.read_count(), 3)
        self.assertEqual(module.read(self.root / 'zero/report.json')['full_workload_speedup'], '1')
        self.run_cli(p, 'zero', '--resume')
        self.assertEqual(self.read_count(), 3)

    def test_baseline_reference_reuses_all_originals_but_selected_catalog_still_executes(self):
        self.run_cli(policy(), 'zero')
        self.run_cli(policy(selected=['a']), 'selected', '--baseline-reference', str(self.root / 'zero'))
        self.assertEqual(self.read_count(), 6)
        r = module.read(self.root / 'selected/report.json')
        self.assertEqual(r['baseline_reference_instances'], 3)
        self.assertEqual(r['measured_instances'], 3)

    def test_partial_baseline_reference_allows_append_only_pilot_then_full_resume(self):
        self.run_cli(policy(), 'zero', '--limit-requests', '1')
        cert = next((self.root / 'zero/baseline-certificates').glob('*.json')); original = cert.read_bytes()
        self.run_cli(policy(selected=['a']), 'chosen', '--limit-requests', '1', '--baseline-reference', str(self.root / 'zero'))
        self.run_cli(policy(), 'zero', '--resume')
        self.assertEqual(cert.read_bytes(), original)
        self.run_cli(policy(selected=['a']), 'chosen', '--resume', '--baseline-reference', str(self.root / 'zero'))
        self.assertEqual(self.read_count(), 6)

    def test_timeout_stays_unknown_and_is_not_retried(self):
        self.fail_ids.add('q-0')
        self.assertEqual(self.run_cli(policy(1), 'failed'), 2)
        self.assertEqual(self.read_count(), 1)
        outcome = module.read(self.root / 'failed/measurements.json')['q-0']
        self.assertIsNone(outcome['baseline_seconds']); self.assertIsNone(outcome['selected_seconds'])
        self.fail_ids.clear()
        self.assertEqual(self.run_cli(policy(1), 'failed', '--resume'), 2)
        self.assertEqual(self.read_count(), 1)

    def test_missing_referenced_baseline_never_falls_back_to_new_measurement(self):
        self.fail_ids.add('q-0')
        self.run_cli(policy(1), 'zero')
        self.fail_ids.clear()
        self.assertEqual(self.run_cli(policy(1, ['a']), 'chosen', '--baseline-reference', str(self.root / 'zero')), 2)
        self.assertEqual(self.read_count(), 1)
        self.run_cli(policy(1, ['a']), 'chosen', '--resume', '--baseline-reference', str(self.root / 'zero'))
        self.assertEqual(self.read_count(), 1)

    def test_unverified_read_attempt_is_never_replayed(self):
        p = policy(1)
        self.run_cli(p, 'run', '--build-only')
        folder = self.root / 'run'
        session = module.read(folder / 'session.json')
        job = module.runner_job(p['requests'][0], 'baseline')
        stem = 'baseline-' + module.fingerprint('q-0')[:24]
        module.dump(folder / (stem + '-read-attempt.json'), {
            'job_sha256': module.fingerprint(job), 'session_sha256': module.fingerprint(session),
            'database': str(self.source),
            'policy': 'one attempt; absent completion evidence is unknown, never implicitly replayed'})
        self.assertEqual(self.run_cli(p, 'run', '--resume'), 2)
        self.assertEqual(self.read_count(), 0)

    def test_interruption_after_checkpoint_recovers_without_reexecuting(self):
        p = policy(1)
        def interrupted(*a, **kw):
            self.collect(*a, **kw)
            raise RuntimeError('Simulated coordinator interruption')
        with patch.object(module, 'collect_read_jobs', interrupted), self.assertRaisesRegex(RuntimeError, 'interruption'):
            self.run_cli(p, 'run')
        self.assertEqual(self.read_count(), 1)
        self.assertEqual(self.run_cli(p, 'run', '--resume'), 0)
        self.assertEqual(self.read_count(), 1)

    def test_online_receipt_requires_exact_commands_and_full_scope(self):
        p = policy(1, online=True)
        folder = self.root / 'proof'; folder.mkdir()
        sandbox = folder / 'sandbox'; self.clone(self.source, sandbox, {})
        job = module.runner_job(p['requests'][0], 'baseline')
        raw = self.batch(None, sandbox, [job], folder, 'job')
        module.sample(raw, job['id'], job)
        raw['queries'][0]['online_commands_sha256'] = 'wrong'
        with self.assertRaisesRegex(ValueError, 'receipt'):
            module.sample(raw, job['id'], job)

    def test_malformed_complete_rows_cannot_be_admitted_as_typed_evidence(self):
        folder = self.root / 'proof'; folder.mkdir()
        job = module.runner_job(policy(1)['requests'][0], 'baseline')
        raw = self.batch(None, self.source, [job], folder, 'job')
        raw['queries'][0]['rows'] = [[1, 2]]
        with self.assertRaisesRegex(ValueError, 'Malformed'):
            module.sample(raw, job['id'], job)

    def test_pipeline_runs_on_owned_clone_once_in_empty_policy(self):
        p = policy(1, online=True)
        p['baseline_schema_commands'] = p['selected_schema_commands'] = ['ALTER TABLE E ADD w INT64']
        self.assertEqual(self.run_cli(p, 'pipeline'), 0)
        self.assertEqual(self.read_count(), 1)
        self.assertEqual(module.read(self.root / 'pipeline/report.json')['storage_bytes'], 0)
        self.run_cli(p, 'pipeline', '--resume')
        self.assertEqual(self.read_count(), 1)

    def test_nonempty_pipeline_baseline_and_selected_each_execute_owned(self):
        self.run_cli(policy(1, ['a'], online=True), 'pipeline')
        reads = [call for call in self.calls if call['jobs']]
        self.assertEqual(len(reads), 2)
        self.assertTrue(all(call['database'] != str(self.source) for call in reads))
        self.assertNotEqual(reads[0]['database'], reads[1]['database'])

    def test_later_domain_qualification_admits_existing_measurements_without_repeating(self):
        p = policy(1, ['a'], online=True)
        p['requests'][0]['selected']['online_commands'] = []
        self.assertEqual(self.run_cli(p, 'pipeline'), 0)
        r = module.read(self.root / 'pipeline/report.json')
        self.assertEqual(r['measured_instances'], 1)
        self.assertEqual(r['qualified_measured_instances'], 0)
        self.assertIsNone(r['full_workload_speedup'])
        audit = self.root / 'audit.json'; module.dump(audit, {'status': 'qualified'})
        with patch('myscripts.audit_frozen_automatic_weights.validate_frozen_weight_qualification', return_value={'q'}):
            self.assertEqual(self.run_cli(p, 'pipeline', '--resume', '--weight-qualification-report', str(audit)), 0)
            self.assertEqual(self.read_count(), 2)
            r = module.read(self.root / 'pipeline/report.json')
            self.assertEqual(r['qualified_measured_instances'], 1)
            self.assertEqual(r['full_workload_speedup'], '1')
            audit.write_text(audit.read_text() + ' ')
            with self.assertRaisesRegex(ValueError, 'qualification identity changed'):
                self.run_cli(p, 'pipeline', '--resume', '--weight-qualification-report', str(audit))
        self.assertEqual(self.read_count(), 2)

    def test_type_or_result_mismatch_is_unknown_and_cannot_supply_speedup(self):
        self.wrong_types = True
        self.assertEqual(self.run_cli(policy(1, ['a']), 'wrong'), 2)
        r = module.read(self.root / 'wrong/report.json')
        self.assertIsNone(r['full_workload_speedup'])
        self.assertEqual(r['measured_instances'], 0)

    def test_changed_frozen_policy_on_resume_is_rejected(self):
        self.run_cli(policy(), 'run', '--limit-requests', '1')
        p = policy(); p['requests'][2]['selected']['cypher'] = 'RETURN 2 AS value'
        with redirect_stdout(io.StringIO()), redirect_stdout(io.StringIO()), self.assertRaises(SystemExit):
            self.run_cli(p, 'run', '--resume')

    def test_tampered_baseline_record_is_rejected(self):
        self.run_cli(policy(), 'zero')
        path = next((self.root / 'zero/records').glob('baseline-*'))
        path.write_text(path.read_text() + ' ')
        with self.assertRaisesRegex(ValueError, 'Immutable baseline evidence'):
            self.run_cli(policy(selected=['a']), 'chosen', '--baseline-reference', str(self.root / 'zero'))

    def test_baseline_request_or_schema_contract_mismatch_rejected(self):
        self.run_cli(policy(), 'zero')
        p = policy(selected=['a']); p['baseline_schema_commands'] = ['ALTER TABLE E ADD w INT64']
        with self.assertRaisesRegex(ValueError, 'same full workload'):
            self.run_cli(p, 'chosen', '--baseline-reference', str(self.root / 'zero'))

    def test_baseline_reference_cannot_be_omitted_on_resume(self):
        self.run_cli(policy(), 'zero')
        p = policy(selected=['a'])
        self.run_cli(p, 'chosen', '--limit-requests', '1', '--baseline-reference', str(self.root / 'zero'))
        with self.assertRaisesRegex(ValueError, 'omitted'):
            self.run_cli(p, 'chosen', '--resume')

    def test_exact_deployment_reference_reuses_build_and_checks_immutable_proof(self):
        p = policy(1, ['a'])
        self.run_cli(p, 'built', '--build-only')
        before = len([c for c in self.calls if c['commands']])
        self.run_cli(p, 'measured', '--deployment-reference', str(self.root / 'built'))
        self.assertEqual(before, len([c for c in self.calls if c['commands']]))
        proof = self.root / 'built/deployment.json'
        proof.write_text(proof.read_text() + ' ')
        with self.assertRaises(SystemExit):
            self.run_cli(p, 'measured', '--resume', '--deployment-reference', str(self.root / 'built'))


if __name__ == '__main__':
    unittest.main()
