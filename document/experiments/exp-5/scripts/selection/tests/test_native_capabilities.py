import copy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from selection.native_capabilities import (MANIFEST_GATE, VERSION, SCOPE_KEYS, GATE_ARTIFACTS,
    registration_input, registration_decisions, eligible_enumeration,
    verify_generation_gate, validate_priced_scope)


def fixture():
    builds = {}
    for name in ('a', 'b', 'c'):
        fill = 'FILL R_' + name + '() FROM (MATCH (x:P),(y:P) RETURN x.id,y.id)'
        builds[name + '-native'] = dict(commands=[fill], branches=[dict(target='R_' + name,
            value_columns=[], presence_column=None, ddl=['CREATE REL TABLE R_' + name + '(FROM P TO P)'], fill=fill)])
    job = registration_input(builds)
    raw = dict(complete=True, compile_only=True, executes_queries=False, executes_fills=False,
        opens_database=False, simulates_ready=True, queries=[], raw_candidate_count=3,
        registered_candidate_count=2, catalog_candidate_ids=['a-native', 'c-native'], candidates=[
            dict(id='a-native', registered=True, index_entries=['fill_a'], physical_reads=[{'table': 'R_a'}]),
            dict(id='b-native', registered=False, index_entries=[], physical_reads=[],
                 failure_stage='register', error='Unsupported DISTINCT source'),
            dict(id='c-native', registered=True, index_entries=['fill_c'], physical_reads=[{'table': 'R_c'}])])
    enumeration = dict(input=dict(queries=[dict(id='q', cypher='RETURN 1', count=100000)]),
        candidates=[dict(id='a'), dict(id='b'), dict(id='c', requires=['b'])],
        uses=[dict(candidate_ids=['a']), dict(candidate_ids=['b']), dict(candidate_ids=['a', 'c'])],
        conflicts=[['a', 'b']])
    native = dict(candidates=[dict(id=name + '-native', enumerated_candidate_id=name) for name in 'abc'])
    return job, raw, enumeration, native


class NativeCapabilityTests(unittest.TestCase):
    def test_all_candidates_are_audited_without_query_search(self):
        job, raw, _, _ = fixture()
        self.assertEqual(job['queries'], [])
        self.assertEqual(job['candidates'][0]['relations'], ['R_a'])
        failures, evidence = registration_decisions(job, raw)
        self.assertEqual(set(failures), {'b-native'})
        self.assertEqual(evidence['registered_candidates'], 2)
        self.assertFalse(evidence['prices_consumed'])
        self.assertEqual(evidence['implicit_rewrite_searches'], 0)

    def test_explicit_failures_remove_dependent_definitions_and_uses_but_keep_history(self):
        job, raw, enumeration, native = fixture()
        before = copy.deepcopy(enumeration)
        failed, audit = registration_decisions(job, raw)
        eligible, evidence = eligible_enumeration(enumeration, native, failed, audit)
        self.assertEqual(enumeration, before)
        self.assertEqual(eligible['input'], before['input'])
        self.assertEqual(eligible['candidates'], [{'id': 'a'}])
        self.assertEqual(eligible['uses'], [{'candidate_ids': ['a']}])
        self.assertEqual(eligible['conflicts'], [])
        self.assertEqual(evidence['excluded_definitions']['b']['error'], 'Unsupported DISTINCT source')
        self.assertEqual(evidence['excluded_definitions']['c']['missing_requires'], ['b'])
        self.assertEqual(evidence['retained_candidates'], 1)

    def test_partial_duplicate_executed_or_unattributed_probes_fail_closed(self):
        job, raw, _, _ = fixture()
        mutations = [lambda r: r.update(complete=False), lambda r: r.update(executes_queries=True),
            lambda r: r.update(queries=[dict(id='q')]), lambda r: r['candidates'].pop(),
            lambda r: r['candidates'][1].update(id='a-native'),
            lambda r: r['candidates'][1].update(failure_stage='environment'),
            lambda r: r['candidates'][1].update(index_entries=['leftover_partial_branch']),
            lambda r: r['candidates'][1].pop('error'),
            lambda r: r['candidates'][0].update(physical_reads=[]),
            lambda r: r.update(catalog_candidate_ids=['a-native']),
            lambda r: r.update(registered_candidate_count=3)]
        for mutation in mutations:
            changed = copy.deepcopy(raw)
            mutation(changed)
            with self.assertRaises(ValueError):
                registration_decisions(job, changed)

    def test_native_owner_map_must_cover_every_logical_definition_once(self):
        job, raw, enumeration, native = fixture()
        failures, audit = registration_decisions(job, raw)
        for mutate in [lambda n: n['candidates'].pop(),
                       lambda n: n['candidates'][0].update(enumerated_candidate_id='b'),
                       lambda n: n['candidates'][0].update(id='unknown-native')]:
            changed = copy.deepcopy(native)
            mutate(changed)
            with self.assertRaises(ValueError):
                eligible_enumeration(enumeration, changed, failures, audit)

    def test_pricing_checks_native_pool_identity_and_allows_maintenance_subsets(self):
        job, raw, enumeration, native = fixture()
        failures, audit = registration_decisions(job, raw)
        _, gate = eligible_enumeration(enumeration, native, failures, audit)
        candidates = [native['candidates'][0]]
        validate_priced_scope(gate, candidates)
        validate_priced_scope(gate, [])
        for registered in ([], ['unrelated-native'], ['c-native'], ['a-native', 'a-native']):
            with self.subTest(registered=registered), self.assertRaises(ValueError):
                validate_priced_scope(dict(gate, registered_native_ids=registered), candidates)
        with self.assertRaisesRegex(ValueError, 'Priced candidates'):
            validate_priced_scope(gate, [native['candidates'][2]])  # Registered, but dependency rejected.
        changed = copy.deepcopy(gate)
        changed['excluded_definitions']['a'] = dict(native_candidate_id='a-native')
        with self.assertRaisesRegex(ValueError, 'Priced candidates'):
            validate_priced_scope(changed, candidates)

    def test_generation_cannot_omit_capability_files_or_protocol_declaration(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory)
            folder = source / 'native-capabilities'
            folder.mkdir()
            artifacts = {}
            for name in GATE_ARTIFACTS:
                path = folder / name
                path.write_text('{}\n')
                artifacts[str(path)] = hashlib.sha256(path.read_bytes()).hexdigest()
            audit = dict(version=VERSION, status='passed_explicit_native_capability_gate',
                input_candidates=3, registered_candidates=2, retained_candidates=1,
                excluded_definitions={'b': {'native_candidate_id': 'b-native'}},
                scope='common pool', prices_consumed=False, history_queries_unchanged=True,
                artifact_sha256=artifacts)
            completed = folder / 'completed.json'
            completed.write_text(json.dumps(audit))
            manifest = dict(native_registration_gate=MANIFEST_GATE)
            generation = dict(native_capability_scope={k: audit[k] for k in SCOPE_KEYS},
                artifact_sha256={**artifacts, str(completed): hashlib.sha256(completed.read_bytes()).hexdigest()})
            self.assertEqual(verify_generation_gate(source, manifest, generation), audit)
            for path in generation['artifact_sha256']:
                changed = copy.deepcopy(generation)
                changed['artifact_sha256'].pop(path)
                with self.subTest(path=path), self.assertRaisesRegex(ValueError, 'omitted or changed'):
                    verify_generation_gate(source, manifest, changed)
            with self.assertRaisesRegex(ValueError, 'declaration'):
                verify_generation_gate(source, {}, generation)
            changed = dict(generation)
            changed.pop('native_capability_scope')
            with self.assertRaisesRegex(ValueError, 'declaration'):
                verify_generation_gate(source, manifest, changed)
            changed = copy.deepcopy(audit)
            changed['artifact_sha256'].pop(str(folder / 'native-builds.json'))
            completed.write_text(json.dumps(changed))
            with self.assertRaisesRegex(ValueError, 'omits required'):
                verify_generation_gate(source, manifest, generation)

    def test_older_experiments_without_any_capability_declaration_remain_explicitly_compatible(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertIsNone(verify_generation_gate(directory, {}, {}))


if __name__ == '__main__':
    unittest.main()
