"""History provenance, grouping, and readable-report regression tests."""

import importlib.util
import collections
import os
import subprocess
import sys
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location(
    "history", ROOT / "myscripts/enumerate_bi_history.py"
)
history = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(history)


class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.query = "MATCH (p:PERSON) WHERE p.id = {} RETURN p"
        (self.root / "q.cypher").write_text(self.query)
        (self.root / "schema.yaml").write_text("schema: {}\n")
        self.manifest = self.root / "manifest.json"
        self.config = self.root / "config.json"
        self.input = self.root / "history.jsonl"
        history.write_json(
            self.manifest,
            {
                "templates": {
                    "q": {
                        "file": "q.cypher",
                        "sha256": history.digest(self.query),
                        "parameter_types": {"person": "INT64"},
                        "substitutions": [{"text": "{}", "parameter": "person"}],
                    }
                },
            },
        )
        history.write_json(self.config, {"schema": "schema.yaml", "carriers": []})

    def run_history(self, rows, **options):
        self.input.write_text("".join(json.dumps(r) + "\n" for r in rows))
        return history.prepare(self.input, self.manifest, self.config, **options)

    def set_query(self, query, types, structural=()):
        (self.root / "q.cypher").write_text(query)
        manifest = history.read_json(self.manifest)
        manifest["templates"]["q"].update({
            "sha256": history.digest(query), "parameter_types": types,
            "structural_parameters": list(structural), "substitutions": [],
        })
        history.write_json(self.manifest, manifest)

    def add_source(self, name, query, types=None, dependencies=(), associate=True):
        path = self.root / (name + ".cypher")
        path.write_text(query)
        manifest = history.read_json(self.manifest)
        manifest.setdefault("computation_sources", {})[name] = {
            "file": path.name, "sha256": history.digest(query),
            "parameter_types": types or {}, "substitutions": [],
            "depends_on": list(dependencies), "origin": "unit-test synthetic computation",
        }
        if associate:
            manifest["templates"]["q"].setdefault("computation_sources", []).append(name)
        history.write_json(self.manifest, manifest)

    def test_specialization_distinguishes_typed_values_and_preserves_history(self):
        rows = [{"query": "q", "parameters": {"person": value}, "count": count,
                 "arrival_time": "2026-10-29T00:00:00Z"}
                for value, count in [(41, 3), (99, 7), (41, 2)]]
        job = self.run_history(rows, specialize_parameters=True, compact_history=True)
        self.assertEqual(len(job["queries"]), 2)
        self.assertEqual(job["history_metadata"]["execution_count"], 12)
        self.assertEqual(job["history_metadata"]["parameter_mode"], "specialized")
        self.assertFalse(job["history_metadata"]["candidate_generation_allowed"])
        with self.assertRaisesRegex(ValueError, "Specialized history"):
            history.require_runtime_independent_history(job)
        self.assertEqual(sorted(q["executions"][0]["count"] for q in job["queries"]), [5, 7])
        self.assertEqual(sorted(q["arrival_windows"][0]["executions"] for q in job["queries"]), [5, 7])
        for query in job["queries"]:
            value = query["executions"][0]["parameters"]["person"]
            self.assertIn(f'CAST("{value}", "INT64")', query["cypher"])
            self.assertNotIn("$person", query["cypher"])

    def test_specialization_does_not_replace_parameter_prefixes_or_quoted_text(self):
        query = 'MATCH (p:PERSON) WHERE p.name = $person AND p.id = $personId RETURN "$person", p.`$person` // $person\n/* $personId */'
        self.set_query(query, {"person": "STRING", "personId": "INT64"})
        payload = '\\" RETURN 0; DELETE p // $personId\n'
        job = self.run_history([{"query": "q", "parameters": {"person": payload, "personId": 7}}],
                               specialize_parameters=True)
        rendered = job["queries"][0]["cypher"]
        self.assertIn('RETURN "$person", p.`$person` // $person', rendered)
        self.assertIn('/* $personId */', rendered)
        self.assertIn('CAST("7", "INT64")', rendered)
        self.assertNotIn(("word", "DELETE"), list(history.cypher_tokens(rendered)))
        self.assertFalse(any(kind == "parameter" for kind, _ in history.cypher_tokens(rendered)))

    def test_specialization_handles_null_empty_lists_temporal_and_interval_values(self):
        types = {"null": "STRING", "empty": "INT64[]", "nested": "LIST<LIST<STRING>>",
                 "day": "DATE", "time": "TIMESTAMP", "span": "INTERVAL", "flag": "BOOL"}
        self.set_query("RETURN " + ", ".join("$" + key for key in types), types)
        parameters = {"null": None, "empty": [], "nested": [["x", None], []],
                      "day": "2024-02-29", "time": "2026-10-29 12:13:14.123456",
                      "span": "2 days 3 hours", "flag": False}
        job = self.run_history([{"query": "q", "parameters": parameters}], specialize_parameters=True)
        rendered = job["queries"][0]["cypher"]
        for text in ['CAST(NULL, "STRING")', 'CAST([], "INT64[]")',
                     'CAST("2024-02-29", "DATE")', 'CAST("2 days 3 hours", "INTERVAL")',
                     '"STRING[][]"', 'CAST(false, "BOOL")']:
            self.assertIn(text, rendered)
        self.assertEqual(job["queries"][0]["executions"][0]["parameters"], parameters)

    def test_specialization_validates_types_ranges_and_declared_parameters(self):
        for value, kind in [(True, "INT64"), (1 << 63, "INT64"), (-1, "UINT64"),
                            (float("inf"), "DOUBLE"), ("2025-02-29", "DATE"),
                            ("", "INTERVAL"), ("[]", "INT64[]"), (1, "STRING"),
                            ("RETURN 1", "INT64"), (None, "STRING'); DELETE p //")]:
            with self.subTest(value=value, kind=kind), self.assertRaises(ValueError):
                history.typed_literal(value, kind)
        self.set_query("RETURN $missing", {})
        with self.assertRaisesRegex(ValueError, "Undeclared runtime parameter"):
            self.run_history([{"query": "q", "parameters": {}}], specialize_parameters=True)

    def test_string_encoding_matches_cypher_tokens_instead_of_json_escapes(self):
        cases = [
            ("", '""'),
            ("ASCII", '"ASCII"'),
            ('a"b\'c', '"a\\"b\'c"'),
            ("a\\b\\", '"a\\\\b\\\\"'),
            ("New_Harvest_–_First_Gathering 中文 😀", '"New_Harvest_–_First_Gathering 中文 😀"'),
            ("line\nnext\r\ttab\b\f", '"line\nnext\r\ttab\b\f"'),
            (r"\u2013\n", '"\\\\u2013\\\\n"'),
        ]
        for value, expected in cases:
            with self.subTest(value=value):
                self.assertEqual(history.cypher_string_literal(value), expected)
                self.assertEqual(history.typed_literal(value, "STRING"),
                                 'CAST(' + expected + ', "STRING")')
                self.assertEqual(list(history.cypher_tokens(expected)), [("quoted", expected)])

    def test_string_encoding_rejects_nul_and_invalid_unicode_before_history_ids(self):
        for value in ["a\x00b", "\ud800", "\udfff", "\ud83d\ude00"]:
            with self.subTest(value=repr(value)), self.assertRaises(ValueError):
                history.typed_literal(value, "STRING")
            with self.subTest(nested=repr(value)), self.assertRaises(ValueError):
                history.typed_literal([[value]], "STRING[][]")
        with self.assertRaises(ValueError):
            history.cypher_string_literal(1)

    def test_string_list_encoding_preserves_unicode_and_control_values(self):
        rendered = history.typed_literal(["–", "\n", r"\n", None], "STRING[]")
        self.assertEqual(rendered,
            'CAST([CAST("–", "STRING"), CAST("\n", "STRING"), '
            'CAST("\\\\n", "STRING"), CAST(NULL, "STRING")], "STRING[]")')

    def test_numeric_interval_uses_declared_placeholder_units_without_guessing(self):
        self.set_query("RETURN INTERVAL('{} HOURS')", {"person": "INTERVAL"})
        manifest = history.read_json(self.manifest)
        manifest["templates"]["q"]["substitutions"] = [
            {"text": "INTERVAL('{} HOURS')", "parameter": "person"}]
        history.write_json(self.manifest, manifest)
        job = self.run_history([{"query": "q", "parameters": {"person": 24}}],
                               specialize_parameters=True)
        self.assertEqual(job["queries"][0]["cypher"], 'RETURN CAST("24 HOURS", "INTERVAL")')
        self.assertEqual(job["queries"][0]["executions"][0]["parameters"], {"person": 24})
        self.add_source("interval_copy", "RETURN $person", {"person": "INTERVAL"})
        job = self.run_history([{"query": "q", "parameters": {"person": 24}}],
                               specialize_parameters=True)
        source = next(q for q in job["queries"] if q["role"] == "computation_source")
        self.assertEqual(source["cypher"], 'RETURN CAST("24 HOURS", "INTERVAL")')
        self.set_query("RETURN $person", {"person": "INTERVAL"})
        with self.assertRaisesRegex(ValueError, "explicit manifest unit"):
            self.run_history([{"query": "q", "parameters": {"person": 24}}],
                             specialize_parameters=True)

    def test_specialized_identity_includes_unused_typed_parameters(self):
        self.set_query("RETURN 1", {"person": "INT64"})
        job = self.run_history([{"query": "q", "parameters": {"person": v}} for v in (1, 2)],
                               specialize_parameters=True)
        self.assertEqual(len(job["queries"]), 2)
        self.assertEqual(job["queries"][0]["cypher"], job["queries"][1]["cypher"])

    def test_specialization_and_structural_path_bounds_form_joint_identity(self):
        query = "MATCH (p:PERSON)-[:KNOWS*1..{}]->(q) WHERE p.id = $person RETURN q"
        self.set_query(query, {"person": "INT64"}, ["bound"])
        manifest = history.read_json(self.manifest)
        manifest["templates"]["q"]["substitutions"] = [{"text": "{}", "parameter": "bound"}]
        history.write_json(self.manifest, manifest)
        job = self.run_history([{"query": "q", "parameters": {"person": person, "bound": bound}}
                                for person, bound in [(1, 2), (1, 3), (2, 2), (1, 2)]],
                               specialize_parameters=True, compact_history=True)
        self.assertEqual(len(job["queries"]), 3)
        self.assertEqual(sorted(q["executions"][0]["count"] for q in job["queries"]), [1, 1, 2])

    def test_computation_dag_preserves_provenance_without_extra_arrivals(self):
        self.add_source("base", "MATCH (p:PERSON) WHERE p.id = $person RETURN p.id", {"person": "INT64"}, associate=False)
        self.add_source("derived", "MATCH (p:PERSON) RETURN p.id", dependencies=["base"])
        rows = [{"query": "q", "parameters": {"person": person}, "count": count,
                 "arrival_time": "2026-10-29T00:00:00Z"} for person, count in [(1, 5), (2, 7)]]
        job = self.run_history(rows, specialize_parameters=True, compact_history=True)
        parents = [q for q in job["queries"] if q["role"] == "workload"]
        sources = [q for q in job["queries"] if q["role"] == "computation_source"]
        self.assertEqual(len(parents), 2)
        self.assertEqual(len(sources), 4)
        self.assertEqual(job["history_metadata"]["execution_count"], 12)
        self.assertEqual(job["history_metadata"]["retained_execution_records"], 2)
        self.assertTrue(all(q["executions"] == [] for q in sources))
        self.assertTrue(all(q["provenance"]["sha256"] and len(q["workload_query_ids"]) == 1 for q in sources))
        ids = {q["id"] for q in sources}
        self.assertTrue(all(set(q["depends_on"]).issubset(ids) for q in sources))
        self.assertTrue(all(len(q["computation_source_query_ids"]) == 2 for q in parents))
        self.assertTrue(all(set(q["computation_source_query_ids"]).issubset(ids) for q in parents))

    def test_shared_computation_sources_reuse_instances_and_union_parent_frequencies(self):
        self.add_source("lookup", "MATCH (p:PERSON) RETURN p.id")
        rows = [{"query": "q", "parameters": {"person": person}, "count": count,
                 "arrival_time": "2026-10-29T00:00:00Z"} for person, count in [(1, 5), (2, 7)]]
        job = self.run_history(rows, specialize_parameters=True, compact_history=True)
        parents = [q for q in job["queries"] if q["role"] == "workload"]
        source = next(q for q in job["queries"] if q["role"] == "computation_source")
        self.assertEqual(len(source["workload_query_ids"]), 2)
        self.assertTrue(all(q["computation_source_query_ids"] == [source["id"]] for q in parents))
        result = {"input": job, "candidates": [{"definition_key": "a"}], "uses": [
            {"source": source["id"] + "/0/0", "definitions": ["a", "a"]},
            {"source": source["id"] + "/0/1", "definitions": ["a"]},
            {"source": parents[0]["id"] + "/0/0", "definitions": ["a"]},
        ]}
        history.annotate_workload(result)
        self.assertEqual(result["workload_summary"]["execution_count"], 12)
        self.assertEqual(result["workload_summary"]["executions_with_candidate"], 12)
        self.assertEqual(result["workload_summary"]["query_variants"], 2)
        self.assertEqual(result["candidate_workload"][0]["execution_count"], 12)
        self.assertEqual(result["candidate_workload"][0]["arrival_windows"][0]["executions"], 12)

    def test_equal_query_text_does_not_donate_unassociated_template_arrivals(self):
        self.add_source("lookup", "MATCH (p:PERSON) RETURN p.id")
        manifest = history.read_json(self.manifest)
        manifest["templates"]["unrelated"] = dict(manifest["templates"]["q"])
        manifest["templates"]["unrelated"].pop("computation_sources")
        history.write_json(self.manifest, manifest)
        job = self.run_history([
            {"query": "q", "parameters": {"person": 1}, "count": 3},
            {"query": "unrelated", "parameters": {"person": 1}, "count": 11},
        ])
        source = next(q for q in job["queries"] if q["role"] == "computation_source")
        result = {"input": job, "candidates": [{"definition_key": "a"}],
                  "uses": [{"source": source["id"] + "/0/0", "definitions": ["a"]}]}
        history.annotate_workload(result)
        self.assertEqual(result["workload_summary"]["execution_count"], 14)
        self.assertEqual(result["candidate_workload"][0]["execution_count"], 3)

    def test_unassociated_sources_are_checked_for_mutations_missing_dependencies_and_cycles(self):
        rows = [{"query": "q", "parameters": {"person": 1}}]
        for query in ["MATCH (p:PERSON) SET p.x = 1 RETURN p", "RETURN 1; CREATE (:PERSON)",
                      "FILL PERSON(x) FROM (RETURN 1)",
                      "/* /* */ CREATE (p:PERSON) RETURN p //*/ RETURN 1"]:
            self.add_source("unused", query, associate=False)
            with self.subTest(query=query), self.assertRaisesRegex(ValueError, "read-only"):
                self.run_history(rows)
        self.add_source("unused", "RETURN 1", dependencies=["missing"], associate=False)
        with self.assertRaisesRegex(ValueError, "Unknown computation source dependency"):
            self.run_history(rows)
        self.add_source("unused", "RETURN 1", dependencies=["unused"], associate=False)
        with self.assertRaisesRegex(ValueError, "Cycle"):
            self.run_history(rows)

    def test_computation_sources_validate_parent_parameter_subset_and_hash(self):
        self.add_source("lookup", "RETURN $person", {"person": "STRING"})
        rows = [{"query": "q", "parameters": {"person": 1}}]
        with self.assertRaisesRegex(ValueError, "parent subset"):
            self.run_history(rows)
        self.add_source("lookup", "RETURN $person", {"person": "INT64"})
        (self.root / "lookup.cypher").write_text("RETURN 2")
        with self.assertRaisesRegex(ValueError, "Computation source changed"):
            self.run_history(rows)

    def test_high_frequency_specialization_reads_each_source_once(self):
        self.add_source("lookup", "RETURN $person", {"person": "INT64"})
        self.input.write_text("".join(json.dumps({"query": "q", "parameters": {"person": n % 2}}) + "\n"
                                      for n in range(1000)))
        original = Path.read_text
        calls = []
        def read(path, *args, **kwargs):
            if path.name.endswith(".cypher"):
                calls.append(path.name)
            return original(path, *args, **kwargs)
        with mock.patch.object(Path, "read_text", read):
            job = history.prepare(self.input, self.manifest, self.config, True,
                                  specialize_parameters=True)
        self.assertEqual(calls.count("q.cypher"), 1)
        self.assertEqual(calls.count("lookup.cypher"), 1)
        self.assertEqual(len(job["queries"]), 4)
        self.assertEqual(job["history_metadata"]["execution_count"], 1000)
        self.assertEqual(job["history_metadata"]["retained_execution_records"], 2)

    def test_values_are_not_materialized_and_counts_are_preserved(self):
        job = self.run_history(
            [
                {
                    "execution_id": "a",
                    "query": "q",
                    "parameters": {"person": 41},
                    "count": 12,
                },
                {
                    "execution_id": "b",
                    "query": "q",
                    "parameters": {"person": 99},
                    "count": 8,
                },
            ]
        )
        self.assertEqual(len(job["queries"]), 1)
        query = job["queries"][0]
        self.assertIn("$person", query["cypher"])
        self.assertNotIn("41", query["cypher"])
        self.assertEqual(sum(e["count"] for e in query["executions"]), 20)

    def test_duplicate_execution_ids_are_not_double_counted(self):
        row = {"execution_id": "a", "query": "q", "parameters": {"person": 1}}
        with self.assertRaisesRegex(ValueError, "Duplicate execution_id"):
            self.run_history([row, row])

    def test_changed_template_is_rejected(self):
        (self.root / "q.cypher").write_text(self.query + " LIMIT 1")
        with self.assertRaisesRegex(ValueError, "Template changed"):
            self.run_history([{"query": "q", "parameters": {"person": 1}}])

    def test_warmup_is_not_workload_frequency(self):
        job = self.run_history(
            [
                {"query": "q", "phase": "warmup", "parameters": {"person": 1}},
                {"query": "q", "phase": "performance", "parameters": {"person": 1}},
            ]
        )
        self.assertEqual(len(job["queries"][0]["executions"]), 1)
        self.assertEqual(len(job["history_metadata"]["skipped"]), 1)

    def test_path_bounds_create_separate_structural_variants(self):
        self.set_query("MATCH (p:PERSON)-[path:KNOWS*1..{}]->(q:PERSON) RETURN p", {}, ["person"])
        manifest = history.read_json(self.manifest)
        spec = manifest["templates"]["q"]
        spec["parameter_types"] = {}
        spec["structural_parameters"] = ["person"]
        spec["substitutions"] = [{"text": "{}", "parameter": "person"}]
        history.write_json(self.manifest, manifest)
        job = self.run_history(
            [
                {"query": "q", "parameters": {"person": 3}},
                {"query": "q", "parameters": {"person": 5}},
            ]
        )
        self.assertEqual(len(job["queries"]), 2)
        for query in job["queries"]:
            self.assertEqual(query["structural_parameter_relationships"], ["path"])
        history.require_runtime_independent_history(job)

    def test_structural_substitution_cannot_inject_query_text(self):
        self.set_query("MATCH (p:PERSON)-[path:KNOWS*1..{}]->(q:PERSON) RETURN p", {}, ["person"])
        manifest = history.read_json(self.manifest)
        spec = manifest["templates"]["q"]
        spec["parameter_types"] = {}
        spec["structural_parameters"] = ["person"]
        spec["substitutions"] = [{"text": "{}", "parameter": "person"}]
        history.write_json(self.manifest, manifest)
        with self.assertRaisesRegex(ValueError, "nonnegative integer"):
            self.run_history([{"query": "q", "parameters": {"person": "1 RETURN 9"}}])

    def test_structural_escape_cannot_hide_a_changing_scalar_value(self):
        manifest = history.read_json(self.manifest)
        manifest['templates']['q']['structural_parameters'] = ['person']
        history.write_json(self.manifest, manifest)
        with self.assertRaisesRegex(ValueError, 'not a relationship path bound'):
            self.run_history([{'query': 'q', 'parameters': {'person': 42}}])

    def test_fixed_constants_and_fixed_bounds_survive_beside_runtime_parameters(self):
        self.set_query("MATCH (p:PERSON)-[fixed:KNOWS*3..5]->(q:PERSON) "
                       "WHERE p.name='China' AND q.id=$person RETURN p", {'person': 'INT64'})
        job = self.run_history([{'query': 'q', 'parameters': {'person': n}} for n in (11, 99)])
        self.assertEqual(len(job['queries']), 1)
        q = job['queries'][0]
        self.assertIn("p.name='China'", q['cypher'])
        self.assertIn('*3..5', q['cypher'])
        self.assertIn('$person', q['cypher'])
        self.assertEqual(q['structural_parameter_relationships'], [])

    def test_export_validation_rejects_parameters_and_legacy_specialization(self):
        with self.assertRaisesRegex(ValueError, 'runtime parameter'):
            history.validate_candidate_parameter_independence({'candidates': [
                {'source_query': 'MATCH(p) WHERE p.id=$id RETURN p'}]})
        history.validate_candidate_parameter_independence({'candidates': [
            {'source_query': "MATCH(p) WHERE p.name='China' RETURN '$not_a_parameter'"}]})
        with self.assertRaisesRegex(ValueError, 'Specialized history'):
            history.validate_candidate_parameter_independence({'input': {
                'history_metadata': {'parameter_mode': 'specialized'}}, 'candidates': []})

    def test_report_keeps_two_reads_of_the_same_definition(self):
        rec = {"rule": "R7", "reads": [0, 1], "required_columns": ["count", "count"]}
        use = {
            "definitions": ["same", "same"],
            "reads": [{"columns": {"count": 0}}, {"columns": {"count": 0}}],
        }
        result = history.recovery_text(rec, use, {"same": "I-1"})
        self.assertIn("I-1.value_0 × I-1.value_0", result)

    def test_unassessed_stages_are_not_reported_as_zero(self):
        job = self.run_history([{"execution_id": "a", "query": "q", "parameters": {"person": 1}}])
        query = job["queries"][0]["id"]
        result = {"input": job, "candidates": [], "uses": [], "coverage": [
            {"query": query, "source": query, "status": "bind_error", "reasons": ["missing schema"]},
            {"query": query, "source": query + "/0/0", "status": "unsupported", "reasons": ["not implemented"]},
            {"query": query, "source": query + "/0/1", "status": "not_applicable", "reasons": ["no path"]},
        ]}
        report, _ = history.render(result)
        self.assertNotIn("| 0 |", report)
        self.assertIn("not evaluated", report)
        self.assertIn("not applicable", report)

    def test_distinct_and_minmax_columns_remain_explicit(self):
        self.assertEqual(history.col_expression({"kind": 2, "distinct": True,
            "expression": {"cypher": "z.score"}}), "COUNT(DISTINCT z.score)")
        self.assertEqual(history.col_expression({"kind": 6,
            "expression": {"cypher": "z.score"}}), "MIN(z.score)")

    @unittest.skipUnless(os.environ.get("NEUG_ENUMERATION_ENGINE"), "set NEUG_ENUMERATION_ENGINE for engine integration")
    def test_expanded_history_matches_expected_and_preserves_frequency(self):
        fixture = ROOT / "examples/cpp/query_templates/ldbc-bi/enumeration"
        output = self.root / "expanded"
        subprocess.run([sys.executable, "-B", str(ROOT / "myscripts/enumerate_bi_history.py"),
            "--history", str(fixture / "synthetic-history-200.jsonl"),
            "--manifest", str(fixture / "manifest.json"),
            "--config", str(fixture / "config.json"),
            "--engine", os.environ["NEUG_ENUMERATION_ENGINE"], "--output", str(output)],
            check=True, capture_output=True, text=True)
        result = history.read_json(output / "result.json")
        expected = history.read_json(fixture / "synthetic-history-200.expected.json")
        self.assertEqual(len(result["candidates"]), expected["candidate_definitions"])
        self.assertEqual(len(result["uses"]), expected["usage_witnesses"])
        self.assertEqual(dict(collections.Counter(r["status"] for r in result["coverage"])),
            expected["coverage_status_counts"])
        self.assertFalse(any(r.get("truncated") for r in result["coverage"]))
        self.assertEqual(sum(e["count"] for q in result["input"]["queries"] for e in q["executions"]), 200)
        definitions = {c["definition_key"] for c in result["candidates"]}
        self.assertEqual(definitions, {key for u in result["uses"] for key in u["definitions"]})
        self.assertFalse(any("$" in c["source_query"] for c in result["candidates"]))
        for row in result["coverage"]:
            if row["status"] in ("unsupported", "bind_error", "error", "not_applicable"):
                self.assertNotIn("candidates", row)
    def test_report_supports_extrema_and_distinct_summary_columns(self):
        for kind, expected in [(6, "MIN(p.score)"), (7, "MAX(p.score)"), (8, "COUNT(DISTINCT p.score)")]:
            self.assertEqual(history.col_expression({"kind": kind, "expression": {"cypher": "p.score"}}), expected)
        use = {"definitions": ["candidate"], "reads": [{"columns": {"value": 0}}]}
        for rule, expected in [("R9min", "MIN(I-1.value_0)"), ("R9max", "MAX(I-1.value_0)"),
                               ("R2distinct", "MAX(I-1.value_0)")]:
            rec = {"rule": rule, "reads": [0], "required_columns": ["value"]}
            self.assertIn(expected, history.recovery_text(rec, use, {"candidate": "I-1"}))

    def test_pinned_bi_templates_have_complete_parameter_maps(self):
        manifest = (
            ROOT / "examples/cpp/query_templates/ldbc-bi/enumeration/manifest.json"
        )
        config = manifest.with_name("config.json")
        metadata = history.read_json(manifest)
        rows = []
        for name, spec in metadata["templates"].items():
            params = {key: "sample" for key in spec["parameter_types"]}
            params.update({key: 3 for key in spec.get("structural_parameters", [])})
            rows.append({"execution_id": name, "query": name, "parameters": params})
        self.input.write_text("".join(json.dumps(r) + "\n" for r in rows))
        job = history.prepare(self.input, manifest, config)
        self.assertEqual(len(job["queries"]), 20)
        for q in job["queries"]:
            self.assertNotIn("{}", q["cypher"])

    def test_compact_arrivals_preserve_counts_windows_and_parameters(self):
        rows = [
            {"execution_id": "a", "query": "q", "parameters": {"person": 1},
             "arrival_time": "2026-10-29T08:00:00.100000+08:00", "count": 2},
            {"execution_id": "b", "query": "q", "parameters": {"person": 1},
             "arrival_time": "2026-10-29T00:00:00.100000Z", "count": 3},
            {"execution_id": "c", "query": "q", "parameters": {"person": 2},
             "arrival_time": "2026-10-29T00:00:01Z", "count": 4},
            {"execution_id": "d", "query": "q", "parameters": {"person": 1},
             "arrival_time": "2026-10-29T00:00:00.050000Z", "count": 1},
        ]
        detailed = self.run_history(rows)
        compact = history.prepare(self.input, self.manifest, self.config, True)
        q = compact["queries"][0]
        self.assertEqual(len(q["executions"]), 2)
        self.assertEqual(sum(e["count"] for e in q["executions"]), 10)
        self.assertEqual(sum(e["records"] for e in q["executions"]), 4)
        self.assertEqual(q["arrival_windows"], detailed["queries"][0]["arrival_windows"])
        arrival = compact["history_metadata"]["arrival_summary"]
        self.assertEqual(arrival["out_of_order_records"], 1)
        self.assertEqual(arrival["average_window_qps"], 5)
        self.assertEqual(arrival["peak_window_qps"], 6)
        self.assertEqual([w["executions"] for w in arrival["windows"]], [6, 4])
        self.assertEqual(arrival["window_count"], 2)

    def test_empty_windows_are_included_in_average_denominator(self):
        job = self.run_history([
            {"query": "q", "parameters": {"person": 1}, "arrival_time": "2026-10-29T00:00:00Z"},
            {"query": "q", "parameters": {"person": 1}, "arrival_time": "2026-10-29T00:00:03Z"},
        ])
        arrival = job["history_metadata"]["arrival_summary"]
        self.assertEqual(arrival["window_count"], 4)
        self.assertEqual(arrival["average_window_qps"], 0.5)
        self.assertEqual(arrival["peak_window_qps"], 1)

    def test_same_timestamp_has_fixed_window_rate(self):
        job = self.run_history([
            {"query": "q", "parameters": {"person": 1}, "arrival_time": "2026-10-29T00:00:00Z"},
            {"query": "q", "parameters": {"person": 1}, "arrival_time": "2026-10-29T00:00:00Z"},
        ])
        self.assertEqual(job["history_metadata"]["arrival_summary"]["average_window_qps"], 2)

    def test_timestamp_validation_does_not_guess_timezone_or_missing_times(self):
        row = {"query": "q", "parameters": {"person": 1}}
        for stamp in ["2026-10-29T00:00:00", "not-a-time", 123]:
            with self.subTest(stamp=stamp), self.assertRaisesRegex(ValueError, "arrival_time"):
                self.run_history([{**row, "arrival_time": stamp}])
        with self.assertRaisesRegex(ValueError, "all have arrival_time"):
            self.run_history([row, {**row, "arrival_time": "2026-10-29T00:00:00Z"}])

    def test_old_history_can_compact_without_inventing_arrival_rates(self):
        self.run_history([
            {"query": "q", "parameters": {"person": 1}, "count": 3},
            {"query": "q", "parameters": {"person": 1}, "count": 7},
        ])
        job = history.prepare(self.input, self.manifest, self.config, True)
        self.assertNotIn("arrival_summary", job["history_metadata"])
        self.assertEqual(len(job["queries"][0]["executions"]), 1)
        self.assertEqual(job["queries"][0]["executions"][0]["count"], 10)

    def test_repeated_arrivals_read_template_only_once(self):
        self.input.write_text("".join(json.dumps({"query": "q", "parameters": {"person": n}}) + "\n" for n in range(100)))
        original = Path.read_text
        calls = []
        def read(path, *args, **kwargs):
            if path == self.root / "q.cypher":
                calls.append(path)
            return original(path, *args, **kwargs)
        with mock.patch.object(Path, "read_text", read):
            job = history.prepare(self.input, self.manifest, self.config, True)
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(job["queries"]), 1)
        self.assertEqual(job["history_metadata"]["execution_count"], 100)

    def test_candidate_frequency_uses_query_union_not_alternative_reads(self):
        window = "2026-10-29T00:00:00.000000Z"
        result = {
            "input": {"history_metadata": {"arrival_summary": {}}, "queries": [
                {"id": "q1", "templates": ["a"], "executions": [{"count": 5}],
                 "arrival_windows": [{"window_start": window, "executions": 5}]},
                {"id": "q2", "templates": ["b"], "executions": [{"count": 7}],
                 "arrival_windows": [{"window_start": window, "executions": 7}]},
            ]},
            "candidates": [{"definition_key": "first", "logical_definition_key": "shared"},
                           {"definition_key": "second", "logical_definition_key": "shared"}],
            "uses": [{"source": "q1/0/0", "definitions": ["first", "first"]},
                     {"source": "q1/0/0", "definitions": ["first", "second"]},
                     {"source": "q1/0/1", "definitions": ["first"]},
                     {"source": "q2/0/0", "definitions": ["first"]}],
        }
        history.annotate_workload(result)
        by_key = {x["definition_key"]: x for x in result["candidate_workload"]}
        self.assertEqual(by_key["first"]["execution_count"], 12)
        self.assertEqual(by_key["first"]["arrival_windows"][0]["executions"], 12)
        self.assertEqual(by_key["second"]["execution_count"], 5)
        self.assertEqual(result["workload_summary"]["executions_with_candidate"], 12)
        self.assertEqual(result["workload_summary"]["logical_candidate_count"], 1)
        self.assertEqual(result["workload_summary"]["physical_candidate_count"], 2)

    def test_search_work_prefers_real_query_totals_over_stage_witness_counts(self):
        result = {"input": {"queries": []}, "candidates": [], "uses": [],
                  "coverage": [{"generated": 999, "combinations": 999}],
                  "query_search": [{"generated": 7, "combinations": 11, "truncated": False}]}
        history.annotate_workload(result)
        self.assertEqual(result["workload_summary"]["search_work"]["generated"], 7)
        self.assertEqual(result["workload_summary"]["search_work"]["combinations"], 11)
        result.pop("query_search")
        history.annotate_workload(result)
        self.assertEqual(result["workload_summary"]["search_work"]["generated"], 999)

    def test_large_report_stream_matches_text_and_resolves_each_source_once(self):
        result = {"input": {"queries": [{"id": "q", "templates": ["q"],
                   "cypher": "MATCH (p) RETURN p", "executions": [{"count": 1}] * 100}],
                   "carriers": [{"kind": "vertex", "source_labels": ["Person"]}]},
                  "candidates": [], "uses": [], "coverage": []}
        for i in range(50):
            key = "definition-" + str(i)
            result["candidates"].append({"definition_key": key, "logical_definition_key": key,
                "source_query": "MATCH (p:Person) RETURN p AS key_0, COUNT(*) AS value_0",
                "keys": ["p"], "nodes": [{"binding": "p", "labels": ["Person"]}],
                "columns": [{"kind": 1, "type": "INT64"}]})
            for _ in range(20):
                result["uses"].append({"source": "q/0/0", "definitions": [key],
                    "reads": [{"carriers": [0], "columns": {"count": 0}, "optional": False}],
                    "recoveries": []})
        original = history.source_query_id
        with mock.patch.object(history, "source_query_id", wraps=original) as resolve:
            expected, ids = history.render(result)
            self.assertLessEqual(resolve.call_count, 4)
        expected_summary = json.loads(json.dumps(result["workload_summary"]))
        output = io.StringIO()
        text, streamed_ids = history.render(result, output=output)
        self.assertIsNone(text)
        self.assertEqual(output.getvalue(), expected)
        self.assertEqual(streamed_ids, ids)
        self.assertEqual(result["workload_summary"], expected_summary)
        self.assertEqual(result["workload_summary"]["execution_count"], 100)
        self.assertTrue(all(x["execution_count"] == 100 for x in result["candidate_workload"]))
        self.assertEqual(expected.count("### I-"), 50)
        self.assertIn("Per-candidate execution equivalence: not verified", expected)
        self.assertIn("Performance and index benefit: not measured", expected)
        self.assertIn("not the number of effective indexes", expected)
        result["uses"][0]["requires_computation_sources"] = ["source-weight-1"]
        dependency_report, _ = history.render(result)
        self.assertIn("Prerequisite computation sources", dependency_report)
        self.assertIn("source-weight-1", dependency_report)
        self.assertIn("do not mean the properties or views are materialized", dependency_report)
        self.assertEqual(result["workload_summary"]["execution_count"], 100)

    def test_json_streaming_and_shared_references_preserve_complete_result(self):
        key = "long-definition-" * 100
        source = "MATCH (n) RETURN n " * 100
        data = {"candidates": [{"definition_key": key, "source_query": source}],
                "uses": [{"definitions": [key, key], "cypher": source}] * 100,
                "parameters": {"text": "中文\n'\"", "number": 2}}
        target = self.root / "large-result.json"
        history.write_json(target, data)
        self.assertEqual(target.read_text(), json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
        loaded = history.read_json(target, share_references=True)
        self.assertEqual(loaded, data)
        self.assertEqual(len(loaded["uses"]), 100)
        self.assertIs(loaded["candidates"][0]["definition_key"], loaded["uses"][0]["definitions"][0])
        self.assertIs(loaded["candidates"][0]["source_query"], loaded["uses"][-1]["cypher"])

    def test_source_query_ids_respect_boundaries_and_reject_ambiguous_prepared_ids(self):
        self.assertEqual(history.source_query_id("q10/0/0", {"q1": {}, "q10": {}}), "q10")
        self.assertEqual(history.source_query_id("q/0", {"q": {}, "q/0": {}}), "q/0")
        with self.assertRaisesRegex(ValueError, "Ambiguous"):
            history.source_query_id("q/0/1", {"q": {}, "q/0": {}})
        with self.assertRaisesRegex(ValueError, "no input query"):
            history.source_query_id("missing/0/0", {"q": {}})

    def test_report_shows_early_pruning_separately_from_rejected_checks(self):
        result = {"input": {"queries": [{"id": "q", "templates": ["q"],
                  "cypher": "MATCH (n) RETURN n", "executions": [{"count": 1}]}]},
                  "candidates": [], "uses": [], "coverage": [{
                      "source": "q/0/0", "status": "no_candidate", "candidates": 0,
                      "reasons": [], "pruned": {"overlapping_edges": 42,
                                                 "optional_key_not_bound": 2}}]}
        text, _ = history.render(result)
        self.assertIn("Pruned early", text)
        self.assertIn("overlapping covered edges (42 times)", text)
        self.assertIn("optional path storage key not bound (2 times)", text)


if __name__ == "__main__":
    unittest.main()
