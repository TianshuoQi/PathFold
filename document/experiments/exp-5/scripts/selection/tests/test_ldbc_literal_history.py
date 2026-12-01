from copy import deepcopy
from fractions import Fraction
import json
from pathlib import Path
import tempfile
import unittest

from selection.engine_root import engine_available

from myscripts.enumerate_bi_history import cypher_tokens, prepare, require_runtime_independent_history
from selection.ldbc_literal_history import (
    BI19_SOURCE_SHA, DEFAULT_MANIFEST, DEFAULT_POOL, aggregate_requests,
    allocate, assert_fully_literal, corrected_spec, design_history, excluded,
    instantiate_literal, sha256, write_history,
)


class LiteralBindingTests(unittest.TestCase):
    def test_binding_only_parameter_tokens_and_exact_declared_placeholders(self):
        source = "// $country '{}'\nRETURN $country, $countryLong, '$country', `a$country`, '{}' /* '{}' */"
        query, _ = instantiate_literal(source, {
            "parameter_types": {"country": "STRING", "countryLong": "STRING", "legacy": "STRING"},
            "substitutions": [{"text": "'{}'", "parameter": "legacy"}],
        }, {"country": "China", "countryLong": "Bolivia", "legacy": "Afghanistan"})
        self.assertIn("// $country '{}'", query)
        self.assertIn("'$country'", query)
        self.assertIn("`a$country`", query)
        self.assertIn("/* '{}' */", query)
        self.assertEqual(query.count('CAST("China", "STRING")'), 1)
        self.assertEqual(query.count('CAST("Bolivia", "STRING")'), 1)
        self.assertFalse(any(kind == "parameter" for kind, _ in cypher_tokens(query)))

    def test_hostile_string_is_data_and_is_not_scanned_as_a_new_placeholder(self):
        value = "'\"\\\n); MATCH (n) DELETE n; // ${} $p `a`"
        query, _ = instantiate_literal("RETURN $p", {"parameter_types": {"p": "STRING"}}, {"p": value})
        tokens = [(kind, token) for kind, token in cypher_tokens(query) if kind != "space"]
        self.assertEqual(tokens[0], ("word", "RETURN"))
        self.assertEqual(sum(kind == "quoted" for kind, _ in tokens), 2)
        self.assertFalse(any(kind in {"parameter", "comment"} for kind, _ in tokens))
        # This is a Cypher token, not a JSON string: the engine accepts an
        # actual newline and does not decode the JSON escape backslash-n.
        self.assertEqual(tokens[3][1], '"\'\\"\\\\\n); MATCH (n) DELETE n; // ${} $p `a`"')
        self.assertIn("\n", tokens[3][1])

    def test_unicode_literal_preserves_the_original_parameter_value(self):
        value = "New_Harvest_–_First_Gathering"
        query, typed = instantiate_literal("RETURN $tag", {
            "parameter_types": {"tag": "STRING"}}, {"tag": value})
        self.assertEqual(query, 'RETURN CAST("New_Harvest_–_First_Gathering", "STRING")')
        self.assertEqual(typed["tag"]["value"], value)
        self.assertEqual(typed["tag"]["pool_value"], value)
        self.assertNotIn("\\u2013", query)

    def test_typed_null_lists_time_interval_and_structural_path(self):
        source = "MATCH ()-[:E*1..{}]->() RETURN $nil, $xs, TIMESTAMP('{}'), INTERVAL('{} HOURS')"
        spec = {"parameter_types": {"nil": "INT64", "xs": "LIST<STRING>", "date": "TIMESTAMP", "delta": "INTERVAL"},
                "structural_parameters": ["bound"],
                "substitutions": [{"text": "{}", "parameter": "bound"},
                                  {"text": "TIMESTAMP('{}')", "parameter": "date"},
                                  {"text": "INTERVAL('{} HOURS')", "parameter": "delta"}]}
        query, typed = instantiate_literal(source, spec, {"bound": 3, "nil": None,
                                                         "xs": ["China", None, "China"],
                                                         "date": "2011-01-01T12:20:30", "delta": 6})
        self.assertIn("*1..3", query)
        self.assertIn('CAST(NULL, "INT64")', query)
        self.assertIn('CAST([CAST("China", "STRING"), CAST(NULL, "STRING"), CAST("China", "STRING")], "STRING[]")', query)
        self.assertIn('CAST("2011-01-01T12:20:30", "TIMESTAMP")', query)
        self.assertEqual(typed["delta"]["value"], "6 HOURS")
        self.assertIn('CAST("6 HOURS", "INTERVAL")', query)
        assert_fully_literal(query)

    def test_nested_lists_empty_lists_boolean_and_quoted_parameter_name(self):
        query, _ = instantiate_literal("RETURN $`odd-name`, $empty, $b", {
            "parameter_types": {"odd-name": "INT64[][]", "empty": "STRING[]", "b": "BOOL"}},
            {"odd-name": [[1, None], [1]], "empty": [], "b": True})
        self.assertIn('CAST([], "STRING[]")', query)
        self.assertIn('CAST(true, "BOOL")', query)
        self.assertEqual(query.count('CAST("1", "INT64")'), 2)

    def test_invalid_typed_values_fail_closed(self):
        for declared, value in [("INT64", True), ("INT64", 1.5), ("INT8", 128),
                                ("UINT64", -1), ("DOUBLE", float("nan")),
                                ("STRING", 12), ("BOOL", 1), ("STRING[]", "x"),
                                ("TIMESTAMP", "not-a-time"), ("DATE", "2025-02-30"),
                                ("INTERVAL", "")]:
            with self.subTest(declared=declared, value=value), self.assertRaises(ValueError):
                instantiate_literal("RETURN $p", {"parameter_types": {"p": declared}}, {"p": value})
        with self.assertRaises(ValueError):
            instantiate_literal("RETURN $p", {"parameter_types": {"p": "INTERVAL"}}, {"p": 1})

    def test_invalid_structure_and_parameter_contracts(self):
        for value in [True, -1, 1.2, "1 + 1", 2**63]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                instantiate_literal("MATCH ()-[:E*1..$b]->() RETURN 1", {"structural_parameters": ["b"]}, {"b": value})
        for source, spec, values in [
            ("RETURN $p", {"parameter_types": {"p": "INT64"}}, {}),
            ("RETURN 1", {"parameter_types": {"p": "INT64"}}, {"p": 1}),
            ("RETURN $unknown", {"parameter_types": {"p": "INT64"}}, {"p": 1}),
            ("RETURN $p", {"parameter_types": {"p": "INT64"}}, {"p": 1, "extra": 2}),
        ]:
            with self.subTest(source=source), self.assertRaises(ValueError):
                instantiate_literal(source, spec, values)

    def test_stale_legacy_placeholders_and_comment_barriers_rejected(self):
        spec = {"parameter_types": {"p": "TIMESTAMP"},
                "substitutions": [{"text": "TIMESTAMP('{}')", "parameter": "p"}]}
        with self.assertRaises(ValueError):
            instantiate_literal("RETURN TIMESTAMP /* separate */ ('{}')", spec, {"p": "2011-01-01"})
        with self.assertRaises(ValueError):
            instantiate_literal("RETURN TIMESTAMP('{}'), '{}'", spec, {"p": "2011-01-01"})
        with self.assertRaises(ValueError):
            instantiate_literal("RETURN '{}'", {"parameter_types": {"p": "STRING"},
                                                "substitutions": [{"text": "'{}'", "parameter": "p", "count": 2}]}, {"p": "x"})

    def test_exact_sql_aggregation_and_real_changes(self):
        records = [{"id": "a", "cypher": "RETURN 1", "count": 7, "lineage_id": "l1"},
                   {"id": "b", "cypher": "RETURN 1", "count": 11, "lineage_id": "l2"},
                   {"id": "c", "cypher": "RETURN 2", "count": 3, "lineage_id": "l3"}]
        owners = {item["cypher"]: item for item in aggregate_requests(records)}
        self.assertEqual(owners["RETURN 1"]["count"], 18)
        self.assertEqual(owners["RETURN 1"]["lineage_ids"], ["l1", "l2"])
        self.assertEqual(sum(owner["count"] for owner in owners.values()), 21)
        with self.assertRaises(ValueError):
            aggregate_requests(records + [records[0]])
        with self.assertRaises(ValueError):
            aggregate_requests([records[0], dict(records[1], online_pipeline={"different": True})])

    def test_excludes_entire_families_without_prefix_overreach(self):
        for name in ["bi14", "BI14a", "bi-14-extra", "14a", "bi14a/query.cypher", "bi15", "15a", "bi15zzz", "bi15-weight"]:
            self.assertTrue(excluded(name), name)
        for name in ["bi1", "bi13", "bi16", "bi140", "bi150"]:
            self.assertFalse(excluded(name), name)

    def test_integer_allocation_deterministic_mass(self):
        self.assertEqual(allocate(11, [("a", Fraction(7)), ("b", Fraction(3))]), {"a": 8, "b": 3})
        self.assertEqual(allocate(5, [("a", Fraction(1)), ("b", Fraction(1))]), {"a": 3, "b": 2})


@unittest.skipUnless(engine_available(), 'needs the PathFold engine source (PATHFOLD_SOURCE)')
class LiteralHistoryIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bundle = design_history()

    def test_real_pool_exact_profile_and_frequencies(self):
        bundle = self.bundle
        self.assertEqual(bundle["profile"]["query_count"], 64)
        self.assertEqual(bundle["profile"]["control_countries"], ["Afghanistan", "Bolivia"])
        self.assertEqual(len(bundle["profile"]["retained_prototypes"]), 18)
        self.assertEqual(set(bundle["profile"]["template_counts"].values()), {5555, 5556})
        self.assertEqual(sum(q["count"] for q in bundle["workload"]["queries"]), 100000)
        self.assertEqual(sum(Fraction(q["frequency_exact"]) for q in bundle["workload"]["queries"]), 1)
        self.assertEqual(sum(row["count"] for row in bundle["designed-records"]), 100000)
        for query in bundle["workload"]["queries"]:
            self.assertEqual(query["id"], "Q-" + sha256(query["cypher"]))
            self.assertEqual(query["parameter_types"], {})
            self.assertEqual(query["executions"][0]["parameters"], {})
            self.assertGreater(len(query["record_ids"]), 1)
            assert_fully_literal(query["cypher"])
        for template in ["bi3", "bi10", "bi11", "bi13"]:
            expected = allocate(bundle["profile"]["template_counts"][template], [("China", Fraction(70)), ("Afghanistan", Fraction(15)), ("Bolivia", Fraction(15))])
            actual = {country: sum(row["count"] for row in bundle["profile"]["context_counts"]
                                   if row["prototype"] == template and row["country"] == country) for country in expected}
            self.assertEqual(actual, expected)

    def test_residual_tuples_shared_between_country_controls_and_provenance_preserved(self):
        selected = self.bundle["profile"]["context_counts"]
        for template in ["bi3", "bi10", "bi11", "bi13"]:
            selected_by_country = {country: {(json.dumps(row["structural_values"], sort_keys=True), row["pool_record_id"])
                                            for row in selected if row["prototype"] == template and row["country"] == country}
                                   for country in ["China", "Afghanistan", "Bolivia"]}
            self.assertEqual(selected_by_country["China"], selected_by_country["Afghanistan"])
            self.assertEqual(selected_by_country["China"], selected_by_country["Bolivia"])
        self.assertEqual(self.bundle["profile"]["parameter_pool_dataset"], "SF1")
        self.assertFalse(self.bundle["profile"]["target_dataset_existence_verified"])
        self.assertFalse(self.bundle["provenance"]["database_opened"])

    def test_source_city_mapping_is_corrected_and_old_source_is_unchanged(self):
        corrections = self.bundle["profile"]["source_mapping_corrections"]
        self.assertEqual(len(corrections), 1)
        self.assertEqual(corrections[0]["source_sha256"], BI19_SOURCE_SHA)
        queries = {q["id"]: q for q in self.bundle["workload"]["queries"]}
        for record in self.bundle["lineage"]["records"].values():
            if record["prototype"] != "bi19a":
                continue
            query = queries[record["query_id"]]["cypher"]
            self.assertIn("city2:PLACE {id: " + record["typed_parameters"]["city2Id"]["literal"] + "}", query)
            self.assertIn("city1:PLACE {id: " + record["typed_parameters"]["city1Id"]["literal"] + "}", query)
        original = json.loads(DEFAULT_MANIFEST.read_text())
        self.assertEqual(original["templates"]["bi19a"]["substitutions"][0]["parameter"], "city1Id")
        with self.assertRaises(ValueError):
            corrected_spec("bi19a", "changed source", original["templates"]["bi19a"])

    def test_online_pipeline_is_preserved_without_extra_arrivals(self):
        registry = self.bundle["manifest"]["computation_sources"]
        self.assertEqual(set(registry), {"bi19-weight", "bi20-weight"})
        online = [q for q in self.bundle["workload"]["queries"] if q["online_pipeline"]]
        self.assertEqual(len(online), 4)
        for query in online:
            pipeline = query["online_pipeline"]
            self.assertTrue(pipeline["full_request_requires_online_updates"])
            self.assertEqual(pipeline["cost_status"], "requires_complete_pipeline_pricing")
            self.assertEqual(pipeline["execution_order"][-1]["cypher"], query["cypher"])
            for producer in pipeline["execution_order"][:-1]:
                self.assertIn("SET ", producer["cypher"])
                self.assertEqual(sha256(producer["cypher"]), producer["sha256"])
                self.assertTrue(producer["writes"])

    def test_all_families_include_bi14_and_the_complete_bi15_pipeline(self):
        from selection.ldbc_generated_experiment import validate_lineage
        bundle = design_history(include_all_families=True)
        self.assertEqual(bundle['workload']['excluded_families'], [])
        self.assertEqual(bundle['profile']['excluded_families'], [])
        validate_lineage(bundle['workload'], bundle['lineage'])
        self.assertEqual({row['family'] for row in bundle['lineage']['records'].values()},
                         {'bi' + str(number) for number in range(1, 21)})
        self.assertEqual(sum(query['count'] for query in bundle['workload']['queries']), 100000)
        self.assertEqual(sum(Fraction(query['frequency_exact'])
                             for query in bundle['workload']['queries']), 1)
        self.assertIn('bi15-weight', bundle['manifest']['computation_sources'])
        queries = {query['id']: query for query in bundle['workload']['queries']}
        for row in bundle['lineage']['records'].values():
            if row['family'] == 'bi15':
                pipeline = queries[row['query_id']]['online_pipeline']
                self.assertTrue(pipeline['full_request_requires_online_updates'])
                self.assertIn('SET ', pipeline['execution_order'][0]['cypher'])

    def test_prepare_accepts_new_literal_business_queries_without_specialized_escape(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "history"
            write_history(directory, self.bundle)
            config = DEFAULT_MANIFEST.parent / "config.json"
            job = prepare(directory / "history.json", directory / "manifest.json", config, compact_history=True)
            require_runtime_independent_history(job)
            business = [q for q in job["queries"] if q["role"] == "workload"]
            self.assertEqual(len(business), 64)
            self.assertEqual(sum(ex["count"] for q in business for ex in q["executions"]), 100000)
            self.assertEqual(sum(q["role"] == "computation_source" for q in job["queries"]), 2)
            self.assertTrue(job["history_metadata"]["candidate_generation_allowed"])
            for query in job["queries"]:
                self.assertEqual(query["parameter_types"], {})
                assert_fully_literal(query["cypher"])
            with self.assertRaises(FileExistsError):
                write_history(directory, self.bundle)

    def test_pool_order_and_latency_do_not_change_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            pool = Path(tmp) / "pool.jsonl"
            rows = [json.loads(line) for line in DEFAULT_POOL.read_text().splitlines()]
            for row in rows:
                row["latency_ms"] = 987654321
                row["estimated_cost"] = -1
            pool.write_text("\n".join(json.dumps(row) for row in reversed(rows)) + "\n")
            other = design_history(parameter_pool=pool)
            for key in ("history", "workload", "lineage", "designed-records", "files", "manifest"):
                self.assertEqual(self.bundle[key], other[key], key)

    def test_stale_template_hash_and_invalid_configuration_are_rejected(self):
        for changes in ({"requests": True}, {"contexts_per_variant": 0},
                        {"control_countries": ["China", "Bolivia"]},
                        {"control_countries": ["Bolivia", "Bolivia"]}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                design_history(**changes)
        with tempfile.TemporaryDirectory() as tmp:
            manifest = json.loads(DEFAULT_MANIFEST.read_text())
            manifest["root"] = str((DEFAULT_MANIFEST.parent / manifest["root"]).resolve())
            manifest["templates"]["bi1"]["sha256"] = "0" * 64
            path = Path(tmp) / "manifest.json"
            path.write_text(json.dumps(manifest))
            with self.assertRaises(ValueError):
                design_history(manifest_path=path)


if __name__ == "__main__":
    unittest.main()
