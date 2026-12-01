"""Real materialization round trips and strict complete-query result evidence."""
import copy
import csv
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from myscripts import measure_index_runtime as collector
from myscripts.index_runtime_workload import bind_query_parameters, expand_execution_workload, schedule_instances
from myscripts.evaluate_index_candidates import inventory


ROOT = Path(__file__).resolve().parents[2]
RUNNER = Path(os.environ.get("NEUG_INDEX_BENCHMARK_RUNNER",
                            ROOT / "build/examples/cpp/benchmark_index_queries"))


def candidate():
    return {"id": "example", "definition_key": "logical/vertex",
            "logical_definition_key": "logical", "keys": ["key_0"],
            "nodes": [{"binding": "key_0", "labels": ["Person"],
                       "primary_key": "id", "primary_key_type": "INT64"}],
            "columns": [{"type": "STRING"}, {"type": "DATE"}, {"type": "TIMESTAMP"}],
            "storage": {"kind": "materialized_rows", "row_label": "MaterializedRows",
                        "physical_access_context": collector.BACKEND,
                        "key_relationship_types": ["MaterializedRef"]},
            "source_query": "MATCH (p:Person)-[:DUP]->(:Copy) "
                            "RETURN p,p.name AS payload,p.birthday AS birthday,p.created AS created"}


class CollectorContractTests(unittest.TestCase):
    def test_new_owned_clone_discards_only_copied_source_lock(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, destination = root / 'source', root / 'clone'
            source.mkdir()
            (source / 'schema').write_text('fixture')
            (source / 'neugdb.lock').write_text('READ:2588506')
            original = collector.snapshot(source)
            collector.clone_owned_database(source, destination, 'test')
            self.assertEqual(collector.snapshot(source), original)
            self.assertEqual((source / 'neugdb.lock').read_text(), 'READ:2588506')
            self.assertFalse((destination / 'neugdb.lock').exists())
            self.assertTrue((destination / '.index-runtime-sandbox').is_file())
            with self.assertRaisesRegex(ValueError, 'must be new'):
                collector.clone_owned_database(source, destination, 'test')

    def test_native_storage_tracks_positive_per_file_growth_and_failure_checkpoint(self):
        growth = collector.allocation_growth({'same': 4096, 'shrinks': 8192, 'removed': 4096},
                                             {'same': 8192, 'shrinks': 4096, 'new': 16384})
        self.assertEqual(growth['allocated_file_growth_bytes'], 20480)
        self.assertEqual(growth['net_allocated_change_bytes'], 12288)
        builds = {'native': {'commands': ['ALTER TABLE Person ADD value INT64', 'FILL (n:Person) RETURN n']}}
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            with patch.object(collector, 'run_batch', return_value={'complete': True, 'process_status': 0}), \
                    patch.object(collector, 'allocation_snapshot', side_effect=[{}, {'native-file': 8192}]):
                storage = collector.materialize_native(None, folder, builds, ['native'], folder, guard=None, timeout=1)
            self.assertEqual(storage['native']['value'], 12288)
            self.assertEqual(storage['native']['physical_access_context'], collector.NATIVE_BACKEND)
            self.assertEqual(storage['native']['metadata_allowance_bytes'], 4096)
            with patch.object(collector, 'run_batch', return_value={'complete': False, 'process_status': 'timeout'}), \
                    patch.object(collector, 'allocation_snapshot', return_value={}):
                with self.assertRaisesRegex(RuntimeError, 'incomplete sandbox'):
                    collector.materialize_native(None, folder, builds, ['native'], folder, guard=None, timeout=1)
            status = json.loads((folder / 'native-build-status.json').read_text())
            self.assertEqual(status['native']['process_status'], 'timeout')
            self.assertFalse(status['native']['complete'])

    def test_checkpoint_expansion_of_existing_data_is_not_charged_to_first_index(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            (folder / '.index-runtime-sandbox').write_text('owned fixture')
            original = {'existing-comment-data': 4096}
            normalized = {'existing-comment-data': 65536}
            indexed = {**normalized, 'new-country-property': 4096}
            with patch.object(collector, 'run_batch', return_value={'complete': True, 'process_status': 0}), \
                    patch.object(collector, 'allocation_snapshot', side_effect=[original, normalized, normalized, indexed]):
                baseline = collector.normalize_owned_clone(None, folder, folder, guard=None, timeout=1)
                storage = collector.materialize_native(None, folder,
                    {'v': {'commands': ['ALTER TABLE Person ADD country STRING', 'FILL Person(country) FROM (...)']}},
                    ['v'], folder, guard=None, timeout=1)
            self.assertEqual(baseline['normalization_growth']['allocated_file_growth_bytes'], 61440)
            self.assertEqual(baseline['index_storage_bytes'], 0)
            self.assertEqual(storage['v']['allocated_file_growth_bytes'], 4096)
            self.assertEqual(storage['v']['value'], 8192)
            self.assertEqual(collector.materialize_native(None, folder, {}, [], folder, guard=None, timeout=1), {})

    def test_shared_parameters_expand_without_changing_candidates_or_arrival_weights(self):
        view = candidate()
        enumeration = {'candidates': [view], 'uses': [{'source': 'shared/0/0',
            'definitions': [view['definition_key']], 'candidate_ids': [view['id']]}],
            'input': {'history_metadata': {'arrival_summary': {'window_count': 98, 'window_seconds': 1}},
                      'queries': [{'id': 'shared', 'templates': ['bi'], 'parameter_types': {'id': 'INT64'},
                          'parameter_mode': 'shared', 'cypher': 'MATCH (p:Person {id:$id}) RETURN p.id',
                          'executions': [{'template': 'bi', 'parameters': {'id': 1}, 'count': 2, 'window_start': 't0'},
                                         {'template': 'bi', 'parameters': {'id': 1}, 'count': 3, 'window_start': 't1'},
                                         {'template': 'bi', 'parameters': {'id': 2}, 'count': 7, 'window_start': 't1'}]}]}}
        before = copy.deepcopy(enumeration)
        result, mapping = expand_execution_workload(enumeration)
        self.assertEqual(enumeration, before)
        self.assertEqual(result['candidates'], enumeration['candidates'])
        self.assertEqual(len(mapping['shared']), 2)
        self.assertEqual(result['execution_expansion']['arrivals'], 12)
        self.assertFalse(result['input']['history_metadata']['candidate_generation_allowed'])
        self.assertEqual(result['input']['history_metadata']['arrival_summary']['window_count'], 98)
        queries, _, counts, _, related, _ = inventory(result)
        first = next(q for q in queries.values() if q['parameters']['id'] == 1)
        self.assertEqual(counts[first['id']], 5)
        self.assertEqual(first['arrival_windows'], [{'window_start': 't0', 'executions': 2},
                                                  {'window_start': 't1', 'executions': 3}])
        self.assertEqual(related[view['id']], set(mapping['shared']))
        self.assertNotIn('$id', first['cypher'])
        self.assertEqual(len(schedule_instances(result, max_parameters_per_template=1)), 1)
        self.assertEqual(len(result['input']['queries']), 2)

    def test_runtime_binding_preserves_fixed_literals_and_uses_declared_interval_units(self):
        spec = {'parameter_types': {'delta': 'INTERVAL', 'personId': 'INT64'},
                'substitutions': [{'parameter': 'delta', 'text': "INTERVAL('{} HOURS')"}]}
        source = "MATCH (p:Person {id:$`personId`})-[:KNOWS*3..5]->() RETURN $delta, 'China', '$personId' // $delta"
        result = bind_query_parameters(source, spec, {'delta': 24, 'personId': 7})
        self.assertIn('24 HOURS', result)
        self.assertIn('*3..5', result)
        self.assertIn("'China', '$personId' // $delta", result)
        self.assertNotIn('$`personId`', result)
        with self.assertRaisesRegex(ValueError, 'explicit manifest unit'):
            bind_query_parameters('$delta', {'parameter_types': {'delta': 'INTERVAL'}}, {'delta': 24})
        with self.assertRaisesRegex(ValueError, 'Missing declared'):
            bind_query_parameters('$missing', spec, {})

    def test_readonly_checkpoint_reuses_only_identical_context_and_preserves_timeout(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            def execute(args, **kwargs):
                collector.dump(args[2], {'complete': True, 'queries': []})
                return SimpleNamespace(returncode=0)
            options = dict(cache_context='engine-and-dataset-fingerprint', resume=True)
            with patch.object(collector.subprocess, 'run', side_effect=execute) as run:
                first = collector.run_batch(Path('/runner'), folder, [], folder, 'test', **options)
                second = collector.run_batch(Path('/runner'), folder, [], folder, 'test', **options)
                self.assertEqual(run.call_count, 1)
                self.assertEqual(first['process_status'], 0)
                self.assertTrue(second['checkpoint_reused'])
                with self.assertRaisesRegex(ValueError, 'inputs/context differ'):
                    collector.run_batch(Path('/runner'), folder, [], folder, 'test', runs=8, **options)
            with patch.object(collector.subprocess, 'run', side_effect=collector.subprocess.TimeoutExpired('runner', 1)):
                failed = collector.run_batch(Path('/runner'), folder, [], folder, 'timeout', **options)
            with patch.object(collector.subprocess, 'run') as run:
                repeated = collector.run_batch(Path('/runner'), folder, [], folder, 'timeout', **options)
                run.assert_not_called()
            self.assertFalse(failed['complete'])
            self.assertEqual(repeated['process_status'], 'timeout')

    def test_physical_realization_gets_separate_identity_without_mutating_logical_input(self):
        original = candidate()
        original["storage"] = {"kind": "vertex", "property": "originalDenseField"}
        enumeration = {"candidates": [original], "uses": [{"candidate_ids": [original["id"]],
                        "definitions": [original["definition_key"]]}]}
        before = copy.deepcopy(enumeration)
        physical, accesses = collector.row_realizations(enumeration, {"Person": ("id", "INT64")})
        self.assertEqual(enumeration, before)
        realized = physical["candidates"][0]
        self.assertNotEqual(realized["id"], original["id"])
        self.assertNotEqual(realized["definition_key"], original["definition_key"])
        self.assertEqual(realized["logical_definition_key"], original["logical_definition_key"])
        self.assertEqual(realized["enumerated_storage"], original["storage"])
        self.assertEqual(physical["uses"][0]["candidate_ids"], [realized["id"]])
        self.assertEqual(accesses[realized["id"]]["physical_access_context"], collector.BACKEND)

    def test_null_storage_values_are_rejected_explicitly(self):
        exported = {"rows": [[json.dumps({"_LABEL": "Person", "id": 1}), None, 0, 0]]}
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(ValueError, "NULL"):
                collector.materialization_commands(candidate(), exported, Path(directory))

    def test_wire_temporal_milliseconds_are_preserved(self):
        self.assertEqual(collector.scalar_csv(1325376000000, "DATE"), "2012-01-01")
        self.assertEqual(collector.scalar_csv(1325376000123, "TIMESTAMP"), "2012-01-01T00:00:00.123")

    def test_duplicate_source_rows_keep_distinct_row_ids_and_reference_edges(self):
        source = [json.dumps({"_LABEL": "Person", "id": 1}), 'pipe|quote"slash\\line\nnext', 0, 0]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            commands, count = collector.materialization_commands(candidate(), {"rows": [source, source]}, path)
            self.assertEqual(count, 2)
            with (path / "MaterializedRows.csv").open(newline="") as stream:
                rows = list(csv.reader(stream, delimiter="|"))
            self.assertEqual([r[0] for r in rows[1:]], ["0", "1"])
            with (path / "MaterializedRef_Person.csv").open(newline="") as stream:
                edges = list(csv.reader(stream, delimiter="|"))
            self.assertEqual(edges[1:], [["0", "1"], ["1", "1"]])
            self.assertEqual(sum(c.startswith("COPY ") for c in commands), 2)

    def test_only_final_result_order_requires_ordered_hashes(self):
        self.assertTrue(collector.ordered_result("MATCH (p:Person) RETURN p.id ORDER BY p.id"))
        for cypher in ("MATCH (p:Person) RETURN p.id", "WITH 1 AS x ORDER BY x RETURN x",
                       "RETURN 'ORDER BY value' AS value", "RETURN 1 AS value // ORDER BY value"):
            with self.subTest(cypher=cypher):
                self.assertFalse(collector.ordered_result(cypher))

    def test_changed_warmup_signature_and_failed_samples_are_rejected(self):
        good = {"ok": True, "row_count": 0, "result_sha256": "a" * 64, "schema_sha256": "b" * 64}
        self.assertEqual(collector.stable_signature({"samples": [good, dict(good)]}),
                         (0, "a" * 64, "b" * 64))
        for bad in ({**good, "schema_sha256": "c" * 64}, {**good, "ok": False}):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "stable"):
                collector.stable_signature({"samples": [bad, good]})

    def test_engine_guard_detects_library_change(self):
        with tempfile.TemporaryDirectory() as directory:
            binary, library = Path(directory) / "runner", Path(directory) / "libengine.so"
            binary.write_bytes(b"runner content")
            library.write_bytes(b"engine before")
            ldd = SimpleNamespace(stdout="libengine.so => " + str(library) + " (0x123)\n")
            with patch.object(collector.subprocess, "run", return_value=ldd):
                guard = collector.EngineGuard(binary)
            guard.verify(full=True)
            library.write_bytes(b"engine after and different")
            with self.assertRaisesRegex(RuntimeError, "Engine changed"):
                guard.verify()


@unittest.skipUnless(RUNNER.is_file(), "Build benchmark_index_queries for real materialization checks")
class CollectorExecutionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.folder = Path(self.temporary.name)
        self.database = self.folder / "database"
        self.database.mkdir()
        (self.database / ".index-runtime-sandbox").write_text("test-owned disposable database")
        self.batch_number = 0
        self.payload = 'pipe|quote"slash\\line\nnext'
        commands = ["CREATE NODE TABLE Person(id INT64,name STRING,birthday DATE,created TIMESTAMP,PRIMARY KEY(id))"]
        for identifier, name in [(1, self.payload), (2, "plain")]:
            # This engine's Cypher lexer treats backslash-n as the character n;
            # a literal newline inside a quoted value creates the intended row.
            literal = json.dumps(name).replace("\\n", "\n")
            commands.append("CREATE (:Person {id:" + str(identifier) + ",name:" + literal +
                            ",birthday:CAST('2012-01-01','DATE')," +
                            "created:CAST('2012-01-01T00:00:00.123','TIMESTAMP')})")
        commands.extend(["CREATE NODE TABLE Copy(id INT64,PRIMARY KEY(id))",
                         "CREATE REL TABLE DUP(FROM Person TO Copy)",
                         "CREATE (:Copy {id:10})", "CREATE (:Copy {id:20})",
                         "MATCH (p:Person),(d:Copy) CREATE (p)-[:DUP]->(d)"])
        self.execute([], commands=commands)

    def execute(self, queries, *, commands=(), runs=3, warmup=1):
        self.batch_number += 1
        result = collector.run_batch(RUNNER, self.database, queries, self.folder,
                                     "batch-" + str(self.batch_number), commands=commands,
                                     runs=runs, warmup=warmup, timeout=45, max_rows=1000)
        log = (self.folder / ("batch-" + str(self.batch_number) + ".log")).read_text()
        self.assertEqual(result["process_status"], 0, log)
        self.assertTrue(result["complete"], log)
        for row in result["queries"]:
            self.assertTrue(row["ok"], row)
            self.assertEqual(len(row["samples"]), runs + warmup)
            self.assertTrue(all(s["elapsed_ms"] > 0 for s in row["samples"]))
        return {row["id"]: row for row in result["queries"]}

    def test_export_copy_roundtrip_keeps_special_strings_duplicate_rows_and_temporal_types(self):
        view = candidate()
        source = self.execute([{"id": "source", "cypher": view["source_query"], "export_rows": True}],
                              runs=1, warmup=0)["source"]
        self.assertEqual(len(source["rows"]), 4)
        self.assertEqual(sorted(row[1] for row in source["rows"]), [self.payload] * 2 + ["plain"] * 2)
        commands, count = collector.materialization_commands(view, source, self.folder)
        self.assertEqual(count, 4)
        self.execute([], commands=commands)
        prefix = "MATCH (p:Person)-[:DUP]->(:Copy) "
        baseline = prefix + "RETURN p.id AS id,p.name AS payload,p.birthday AS birthday,p.created AS created"
        alternative = ("MATCH (r:MaterializedRows)-[:MaterializedRef]->(p:Person) "
                       "RETURN p.id AS id,r.value_0 AS payload,r.value_1 AS birthday,r.value_2 AS created")
        rows = self.execute([{"id": "baseline", "cypher": baseline, "export_rows": True},
                             {"id": "joint", "cypher": alternative, "export_rows": True}])
        expected = [[1, self.payload, 1325376000000, 1325376000123]] * 2 + \
                   [[2, "plain", 1325376000000, 1325376000123]] * 2
        for row in rows.values():
            self.assertEqual(sorted(row["rows"]), expected, row["id"])
        for field in ("result_sha256", "schema_sha256", "row_count"):
            signatures = {s[field] for row in rows.values() for s in row["samples"]}
            self.assertEqual(len(signatures), 1, (field, rows))

    def test_bag_hash_ignores_order_and_ordered_hash_preserves_it(self):
        queries = []
        for ordered in (False, True):
            for direction in ("ASC", "DESC"):
                queries.append({"id": str(ordered) + direction, "ordered": ordered,
                                "cypher": "MATCH (p:Person) RETURN p.id AS value ORDER BY value " + direction})
        rows = self.execute(queries)
        digest = lambda identifier: rows[identifier]["samples"][0]["result_sha256"]
        self.assertEqual(digest("FalseASC"), digest("FalseDESC"))
        self.assertNotEqual(digest("TrueASC"), digest("TrueDESC"))

    def test_one_materialization_reused_for_multiple_parameter_instances(self):
        view = candidate()
        source = self.execute([{'id': 'source', 'cypher': view['source_query'], 'export_rows': True}],
                              runs=1, warmup=0)['source']
        commands, count = collector.materialization_commands(view, source, self.folder)
        self.execute([], commands=commands)
        self.assertEqual(count, 4)
        original = 'MATCH (p:Person {id:$id})-[:DUP]->(:Copy) RETURN p.id AS id,p.name AS payload'
        rewritten = ('MATCH (r:MaterializedRows)-[:MaterializedRef]->(p:Person) WHERE p.id=$id '
                     'RETURN p.id AS id,r.value_0 AS payload')
        spec = {'parameter_types': {'id': 'INT64'}}
        for identifier in (1, 2, 999):
            jobs = [{'id': name, 'cypher': bind_query_parameters(text, spec, {'id': identifier})}
                    for name, text in [('base', original), ('rewrite', rewritten)]]
            measured = self.execute(jobs)
            self.assertEqual(collector.stable_signature(measured['base']),
                             collector.stable_signature(measured['rewrite']))

    def test_prepared_query_restores_binder_dependent_names_with_order_and_values_intact(self):
        baseline = 'MATCH (p:Person)-[:DUP]->(c:Copy) RETURN p.id,p.name ORDER BY p.id DESC'
        proposal = 'MATCH (c:Copy)<-[:DUP]-(p:Person) RETURN p.id,p.name ORDER BY p.id DESC'
        rows = self.execute([{'id': 'original', 'cypher': baseline, 'ordered': True},
                             {'id': 'proposal', 'cypher': proposal, 'ordered': True}])
        self.assertNotEqual(rows['original']['columns'], rows['proposal']['columns'])
        prepared = {'jobs': [{'id': 'job', 'cypher': proposal}], 'pending_plans': [
            {'id': 'plan', 'query_id': 'q', 'evidence': {'components': [{'owner': 'q', 'job_id': 'job'}]}}]}
        aligned = collector.align_prepared_result_columns(prepared, {'q': rows['original']})
        self.assertEqual(prepared['jobs'][0]['cypher'], proposal)
        result = self.execute([{'id': 'aligned', 'cypher': aligned['jobs'][0]['cypher'], 'ordered': True}])
        self.assertEqual(collector.stable_signature(rows['original']),
                         collector.stable_signature(result['aligned']))

    def test_read_batch_keeps_each_full_result_and_failed_middle_query(self):
        entries = [{'stem': 'batched-' + name, 'query': {'id': name, 'cypher': text}}
                   for name, text in [('first', 'MATCH (p:Person) RETURN p.id'),
                                      ('invalid', 'THIS IS NOT CYPHER'),
                                      ('last', 'MATCH (p:Person) RETURN p.name')]]
        result = collector.collect_read_jobs(RUNNER, self.database, entries, self.folder,
            batch_size=3, runs=3, warmup=1, timeout=45, max_rows=1000, cache_context='fixture')
        self.assertFalse(result['batched-invalid']['queries'][0]['ok'])
        reference = self.execute([entry['query'] for entry in entries if entry['query']['id'] != 'invalid'])
        for name in ('first', 'last'):
            row = result['batched-' + name]['queries'][0]
            self.assertTrue(row['ok'])
            self.assertEqual(collector.stable_signature(row), collector.stable_signature(reference[name]))
        with patch.object(collector.subprocess, 'Popen') as launch:
            reused = collector.collect_read_jobs(RUNNER, self.database, entries, self.folder,
                batch_size=3, runs=3, warmup=1, timeout=45, max_rows=1000, cache_context='fixture', resume=True)
            launch.assert_not_called()
        self.assertTrue(all(row['checkpoint_reused'] for row in reused.values()))

    def test_empty_results_and_nested_empty_lists_keep_schema_types(self):
        queries = [
            {"id": "empty_integer", "cypher": "MATCH (p:Person) WHERE p.id<0 RETURN p.id AS value"},
            {"id": "empty_string", "cypher": "MATCH (p:Person) WHERE p.id<0 RETURN p.name AS value"},
            {"id": "integer_list", "cypher": "MATCH (p:Person) WHERE p.id<0 RETURN collect(p.id) AS value"},
            {"id": "string_list", "cypher": "MATCH (p:Person) WHERE p.id<0 RETURN collect(p.name) AS value"}]
        rows = self.execute(queries)
        for first, second in (("empty_integer", "empty_string"), ("integer_list", "string_list")):
            left, right = rows[first]["samples"][0], rows[second]["samples"][0]
            self.assertEqual(left["result_sha256"], right["result_sha256"])
            self.assertNotEqual(left["schema_sha256"], right["schema_sha256"])


if __name__ == "__main__":
    unittest.main()
