"""Measured complete-plan cost contracts, scope, and selection integration."""

import copy
from fractions import Fraction
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from myscripts import index_runtime_costs as runtime
from myscripts.index_selection import optimize


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


class RuntimeCostTests(unittest.TestCase):
    def setUp(self):
        self.enumeration = {
            "input": {"queries": [{"id": "q", "cypher": "RETURN 1 AS value", "executions": [{"count": 20}]}],
                      "history_metadata": {"arrival_summary": {"window_count": 10, "window_seconds": 1}}},
            "candidates": [{"id": "a", "definition_key": "A"}, {"id": "b", "definition_key": "B"}],
            "uses": [{"source": "q/0/0", "definitions": ["A"]},
                     {"source": "q/0/1", "definitions": ["B"]}]}
        self.context = {"id": "measured-test", "dataset": "isolated fixture",
                        "parameter_distribution": "fixed", "resources": "one thread",
                        "physical_access_context": "tuple_row_reference_backend",
                        "semantic_validation": "passed",
                        "fingerprints": {key: digest(key) for key in ("dataset", "engine", "parameters", "resources")}}
        self.measurements = {"context": self.context,
                             "queries": {"q": {"baseline": self.record("baseline", [100, 110, 90]),
                                               "alternatives": [self.record("a", [80, 70, 60], ["a"]),
                                                                self.record("b", [80, 75, 70], ["b"]),
                                                                self.record("joint", [22, 20, 18], ["a", "b"])]}}}
        self.storage = {cid: {"value": 100, "evidence": "estimated", "provenance": "actual source rows times explicit row layout",
                              "physical_access_context": self.context["physical_access_context"],
                              "layout": "tuple rows and references", "record_count": 5, "bytes_per_record": 20}
                        for cid in ("a", "b")}

    def record(self, identifier, times, views=()):
        signature = {"ok": True, "row_count": 1, "result_sha256": digest("typed row 1"),
                     "schema_sha256": digest("value:INT64")}
        query = next(q for q in self.enumeration["input"]["queries"] if q["id"] == "q")
        return {"id": identifier, "context_id": self.context["id"],
                "engine_fingerprint": self.context["fingerprints"]["engine"],
                "physical_access_context": self.context["physical_access_context"],
                "original_query_sha256": runtime.query_sha256(query["cypher"]),
                "query_sha256": (runtime.query_sha256(query["cypher"]) if identifier == "baseline"
                                 else digest(identifier + " executed Cypher")),
                "cost_scope": "whole_query", "requires": list(views), "explicit_views": list(views),
                "read_use_count": len(views), "semantic_check": "passed",
                "samples": [{**signature, "phase": "warmup", "elapsed_ms": 9999}] +
                           [{**signature, "phase": "timed", "elapsed_ms": value} for value in times]}

    def build(self, **kwargs):
        return runtime.build_runtime_profile(self.enumeration, self.measurements, self.storage,
                                              budget_bytes=kwargs.pop("budget_bytes", 200), **kwargs)

    def test_full_joint_median_cost_reaches_evaluator_and_selector(self):
        self.enumeration['plan_generation'] = {'truncated': True, 'limits': {'max_plans': 3}}
        result = self.build()
        self.assertEqual(result["evaluation"]["status"], "ready")
        profile = result["cost_profile"]
        self.assertEqual(profile["cost_unit"], "seconds")
        self.assertEqual(profile["query_costs"]["q"]["baseline"]["value"], "1/10")
        joint = next(p for p in profile["query_costs"]["q"]["alternatives"] if p["id"] == "joint")
        self.assertEqual(joint["cost"]["value"], "1/50")
        self.assertEqual(joint["cost"]["evidence"], "measured")
        self.assertEqual(joint["cost"]["measurement_summary"]["sample_count"], 3)
        self.assertEqual(joint["cost"]["measurement_summary"]["warmup_count"], 1)
        selected = optimize(result["evaluation"]["problem"])
        self.assertEqual(set(selected["selected"]), {"a", "b"})
        self.assertEqual(selected["objective"], "4/25")  # 2 arrivals/s * (0.100 - 0.020)
        self.assertNotEqual(selected["objective"], str(2 * (Fraction(100 - 70 + 100 - 75, 1000))))
        self.assertEqual(profile["runtime_validation"]["throughput_prediction"], None)
        self.assertFalse(profile["plan_generation"]["complete"])
        self.assertTrue(profile['plan_generation']['truncated'])
        self.assertEqual(profile['plan_generation']['source_generation']['limits']['max_plans'], 3)

    def test_unknown_and_failed_baselines_are_not_zero_cost(self):
        for bad in (None, {"samples": []}):
            with self.subTest(bad=bad):
                self.measurements["queries"]["q"]["baseline"] = bad
                result = self.build()
                self.assertEqual(result["evaluation"]["status"], "needs_cost_data")
                self.assertIsNone(result["cost_profile"]["query_costs"]["q"]["baseline"]["value"])
                self.assertEqual(result["report"]["coverage"]["measured_alternatives"], 0)
                partial = self.build(allow_partial_workload=True)
                self.assertEqual(partial["evaluation"]["status"], "needs_cost_data")
                self.assertEqual(partial["report"]["coverage"]["retained_business_queries"], 1)
        self.measurements["queries"]["q"] = None
        self.assertEqual(self.build()["evaluation"]["status"], "needs_cost_data")

    def test_parameter_instance_identity_and_real_arrival_coverage_are_required(self):
        query = self.enumeration['input']['queries'][0]
        query.update(shared_query_id='shared', parameter_sha256=digest('id=1'), template_id='bi')
        # Hashing the same Cypher text is insufficient if a declared parameter
        # is unused in that particular rewrite or specialized structural path.
        self.assertEqual(self.build()['evaluation']['status'], 'needs_cost_data')
        for record in [self.measurements['queries']['q']['baseline']] + self.measurements['queries']['q']['alternatives']:
            record.update(shared_query_id='shared', parameter_sha256=digest('id=1'))
        self.enumeration['input']['queries'].append({'id': 'unmeasured', 'cypher': 'RETURN 2 AS value',
            'template_id': 'bi', 'executions': [{'count': 80}]})
        result = self.build(allow_partial_workload=True)
        coverage = result['report']['coverage']
        self.assertEqual(coverage['measured_baseline_arrivals'], '20')
        self.assertEqual(coverage['missing_baseline_arrivals'], '80')
        self.assertEqual(coverage['parameter_coverage_by_template']['bi']['instances'], 2)
        self.assertEqual(coverage['parameter_coverage_by_template']['bi']['measured_instances'], 1)
        self.assertEqual(result['cost_profile']['history_window_seconds'], 10)
        self.measurements['queries']['q']['alternatives'][0]['parameter_sha256'] = digest('wrong')
        result = self.build(allow_partial_workload=True)
        self.assertTrue(any('parameter identity' in row['reason'] for row in result['report']['rejected']))

    def test_failed_timeout_nonpositive_and_nonfinite_samples_reject_plan(self):
        original = copy.deepcopy(self.measurements)
        for bad in ({"ok": False, "error": "timeout"}, {"elapsed_ms": 0}, {"elapsed_ms": -1},
                    {"elapsed_ms": "NaN"}, {"elapsed_ms": True}, {"elapsed_ms": None},
                    {"phase": "unknown"}, {"row_count": -1}, {"row_count": True}):
            self.measurements = copy.deepcopy(original)
            self.measurements["queries"]["q"]["alternatives"][2]["samples"][2].update(bad)
            with self.subTest(bad=bad):
                result = self.build()
                self.assertEqual(len(result["cost_profile"]["query_costs"]["q"]["alternatives"]), 2)
                self.assertEqual(result["report"]["rejected"][0]["plan"], "joint")

    def test_whole_query_baseline_must_execute_the_original_prepared_query(self):
        baseline = self.measurements["queries"]["q"]["baseline"]
        baseline["query_sha256"] = digest("different query with the same typed result")
        result = self.build()
        self.assertEqual(result["evaluation"]["status"], "needs_cost_data")
        self.assertIsNone(result["cost_profile"]["query_costs"]["q"]["baseline"]["value"])
        self.assertEqual(result["report"]["coverage"]["measured_alternatives"], 0)
        self.assertIn("executed-query hash differs", result["report"]["rejected"][0]["reason"])

    def test_stable_typed_empty_result_is_valid_but_changed_result_is_rejected(self):
        for record in [self.measurements["queries"]["q"]["baseline"], *self.measurements["queries"]["q"]["alternatives"]]:
            for sample in record["samples"]:
                sample.update(row_count=0, result_sha256=digest("typed empty rows"))
        self.assertEqual(self.build()["evaluation"]["status"], "ready")
        for sample in self.measurements["queries"]["q"]["alternatives"][2]["samples"]:
            sample["schema_sha256"] = digest("value:STRING")
        rejected = self.build()["report"]["rejected"]
        self.assertIn("differ from measured baseline", rejected[0]["reason"])
        for sample in self.measurements["queries"]["q"]["alternatives"][1]["samples"]:
            sample["result_sha256"] = digest("different result")
        self.assertEqual(len(self.build()["report"]["rejected"]), 2)

    def test_sample_drift_and_insufficient_warmup_or_repeats_reject_plan(self):
        original = copy.deepcopy(self.measurements)
        for change in (lambda r: r["samples"][1].update(result_sha256=digest("different")),
                       lambda r: r["samples"].pop(), lambda r: r["samples"].pop(0)):
            self.measurements = copy.deepcopy(original)
            change(self.measurements["queries"]["q"]["alternatives"][2])
            self.assertEqual(len(self.build()["report"]["rejected"]), 1)

    def single_observations(self):
        self.measurements["context"]["measurement_protocol"] = {"timed_runs": 1, "warmup_runs": 0}
        for record in [self.measurements["queries"]["q"]["baseline"], *self.measurements["queries"]["q"]["alternatives"]]:
            record["samples"] = [record["samples"][1]]

    def test_explicit_single_observation_without_warmup_reaches_selection(self):
        self.single_observations()
        result = self.build()
        self.assertEqual(result["evaluation"]["status"], "ready")
        validation = result["cost_profile"]["runtime_validation"]
        self.assertEqual(validation["measurement_protocol"], {"timed_runs": 1, "warmup_runs": 0})
        self.assertEqual((validation["min_samples"], validation["min_warmup"]), (1, 0))
        self.assertEqual(validation["sample_count_policy"], "exact_explicit_protocol")
        joint = result["cost_profile"]["query_costs"]["q"]["alternatives"][-1]
        self.assertEqual(joint["cost"]["value"], "11/500")
        self.assertEqual(joint["cost"]["measurement_summary"]["sample_count"], 1)
        self.assertEqual(joint["cost"]["measurement_summary"]["warmup_count"], 0)
        self.assertEqual(set(optimize(result["evaluation"]["problem"])["selected"]), {"a", "b"})

    def test_single_observation_needs_explicit_protocol(self):
        self.single_observations()
        self.measurements["context"].pop("measurement_protocol")
        self.assertEqual(self.build()["evaluation"]["status"], "needs_cost_data")

    def test_explicit_protocol_rejects_missing_extra_and_warm_samples(self):
        self.single_observations()
        original = copy.deepcopy(self.measurements)
        for change in (lambda r: r["samples"].clear(),
                       lambda r: r["samples"].append(copy.deepcopy(r["samples"][0])),
                       lambda r: r["samples"].append({**r["samples"][0], "phase": "warmup"})):
            self.measurements = copy.deepcopy(original)
            change(self.measurements["queries"]["q"]["alternatives"][2])
            result = self.build()
            self.assertEqual(len(result["cost_profile"]["query_costs"]["q"]["alternatives"]), 2)
        self.measurements = copy.deepcopy(original)
        self.measurements["queries"]["q"]["alternatives"][2]["samples"][0]["schema_sha256"] = digest("wrong single schema")
        self.assertIn("differ from measured baseline", self.build()["report"]["rejected"][0]["reason"])

    def test_explicit_measurement_protocol_must_be_complete_integer_counts(self):
        for protocol in (None, {}, {"timed_runs": 0, "warmup_runs": 0},
                         {"timed_runs": True, "warmup_runs": 0}, {"timed_runs": 1, "warmup_runs": -1},
                         {"timed_runs": 1, "warmup_runs": False}, {"timed_runs": "1", "warmup_runs": 0}):
            self.measurements["context"]["measurement_protocol"] = protocol
            with self.subTest(protocol=protocol), self.assertRaises(ValueError):
                self.build()

    def test_legacy_minimum_contract_still_accepts_additional_samples(self):
        for record in [self.measurements["queries"]["q"]["baseline"], *self.measurements["queries"]["q"]["alternatives"]]:
            record["samples"].append(copy.deepcopy(record["samples"][-1]))
        self.assertEqual(self.build()["evaluation"]["status"], "ready")

    def test_context_engine_parameters_and_physical_access_are_checked(self):
        original = copy.deepcopy(self.measurements)
        for field, value in (("context_id", "other"), ("engine_fingerprint", digest("old engine")),
                             ("physical_access_context", "dense_vertex_fields"),
                             ("original_query_sha256", digest("other parameters")),
                             ("query_sha256", "not-a-hash"), ("cost_scope", "local_delta"),
                             ("semantic_check", "not_checked")):
            self.measurements = copy.deepcopy(original)
            self.measurements["queries"]["q"]["alternatives"][2][field] = value
            with self.subTest(field=field):
                self.assertEqual(len(self.build()["report"]["rejected"]), 1)
        self.measurements = copy.deepcopy(original)
        self.measurements["context"]["semantic_validation"] = "failed_timestamp_consistency"
        with self.assertRaisesRegex(ValueError, "semantic validation"):
            self.build()
        self.measurements = copy.deepcopy(original)
        self.measurements["context"]["fingerprints"] = None
        with self.assertRaisesRegex(ValueError, "fingerprints must be an object"):
            self.build()

    def test_storage_from_another_backend_cannot_enable_plan(self):
        self.storage["b"]["physical_access_context"] = "dense_vertex_fields"
        result = self.build()
        self.assertEqual([p["id"] for p in result["cost_profile"]["query_costs"]["q"]["alternatives"]], ["a"])
        self.assertEqual([c["id"] for c in result["enumeration"]["candidates"]], ["a"])
        self.assertEqual(len(result["report"]["rejected"]), 3)

    def test_partial_workload_is_opt_in_and_retains_original_arrival_denominator(self):
        self.enumeration["input"]["queries"].append({"id": "q2", "cypher": "RETURN 2", "executions": [{"count": 80}]})
        strict = self.build()
        self.assertEqual(strict["evaluation"]["status"], "needs_cost_data")
        partial = self.build(allow_partial_workload=True)
        self.assertEqual(partial["evaluation"]["status"], "ready")
        coverage = partial["report"]["coverage"]
        self.assertEqual(coverage["original_arrivals"], "100")
        self.assertEqual(coverage["retained_arrivals"], "20")
        self.assertEqual(coverage["omitted_queries"], ["q2"])
        self.assertEqual(partial["evaluation"]["problem"]["queries"][0]["frequency"], "2")

    def test_dependency_storage_is_counted_once_without_becoming_a_read(self):
        self.measurements["queries"]["q"]["alternatives"] = [self.record("only-a", [20, 21, 19], ["a"])]
        result = self.build(candidate_dependencies={"a": ["b"]})
        problem = result["evaluation"]["problem"]
        self.assertEqual(result["evaluation"]["status"], "ready")
        self.assertEqual(problem["queries"][0]["plans"][0]["explicit_views"], ["a"])
        selected = optimize(problem)
        self.assertEqual(set(selected["selected"]), {"a", "b"})
        self.assertEqual(selected["size_bytes"], "200")
        self.assertTrue(result["cost_profile"]["candidate_costs"]["b"]["no_read_benefit"])

    def test_source_pipeline_must_account_for_every_dependency(self):
        self.enumeration["input"]["queries"][0]["computation_source_query_ids"] = ["source"]
        self.enumeration["input"]["queries"].append({"id": "source", "role": "computation_source",
            "cypher": "RETURN 1", "executions": [], "depends_on": [], "workload_query_ids": ["q"]})
        self.assertEqual(self.build()["evaluation"]["status"], "needs_cost_data")
        declarations = {"source": {"state": "preexisting", "evidence": "measured", "context_id": self.context["id"],
                                    "provenance": "snapshot already has correctly checked source values"}}
        for record in [self.measurements["queries"]["q"]["baseline"], *self.measurements["queries"]["q"]["alternatives"]]:
            record["cost_scope"] = "whole_query_pipeline"
            record["pipeline"] = {"complete": True, "required_sources": ["source"], "timed_sources": [],
                                  "preexisting_sources": ["source"], "materialized_sources": []}
        # A complete pipeline can hash multiple executed statements; preserve
        # that contract while requiring the original consumer hash separately.
        self.measurements["queries"]["q"]["baseline"]["query_sha256"] = digest("complete pipeline statements")
        self.assertEqual(self.build(computation_sources=declarations)["evaluation"]["status"], "ready")
        self.measurements["queries"]["q"]["alternatives"][2]["pipeline"]["preexisting_sources"] = []
        self.assertIn("omits", self.build(computation_sources=declarations)["report"]["rejected"][0]["reason"])

    def test_nested_pipeline_requires_shared_source_once_and_materialization_provider(self):
        query = self.enumeration["input"]["queries"][0]
        query["computation_source_query_ids"] = ["left", "right"]
        for name, requires in (("shared", []), ("left", ["shared"]), ("right", ["shared"])):
            self.enumeration["input"]["queries"].append({"id": name, "role": "computation_source",
                "cypher": "RETURN 1", "executions": [], "depends_on": requires, "workload_query_ids": ["q"]})
        records = [self.measurements["queries"]["q"]["baseline"], *self.measurements["queries"]["q"]["alternatives"]]
        for record in records:
            record["cost_scope"] = "whole_query_pipeline"
            record["pipeline"] = {"complete": True, "required_sources": ["shared", "left", "right"],
                                  "timed_sources": ["shared", "left", "right"],
                                  "preexisting_sources": [], "materialized_sources": []}
        declarations = {source: {"state": "candidates", "requires": ["a"], "evidence": "measured",
                                 "context_id": self.context["id"], "provenance": "actual materialization fixture"}
                        for source in ("shared", "left", "right")}
        # Candidate uses in this fixture are source independent; they are kept
        # so the explicit pipeline test is not conflated with build dependencies.
        for use in self.enumeration["uses"]:
            use["requires_computation_sources"] = []
        valid = self.build(computation_sources=declarations)
        self.assertEqual(valid["evaluation"]["status"], "ready")
        joint = self.measurements["queries"]["q"]["alternatives"][2]
        joint["pipeline"].update(timed_sources=["shared", "right"], materialized_sources=["left"])
        self.assertEqual(self.build(computation_sources=declarations)["evaluation"]["status"], "ready")
        # A b-only plan cannot claim to use a source materialized by a.
        other = self.measurements["queries"]["q"]["alternatives"][1]
        other["pipeline"].update(timed_sources=["shared", "right"], materialized_sources=["left"])
        rejected = self.build(computation_sources=declarations)["report"]["rejected"]
        self.assertIn("physical providers", rejected[0]["reason"])
        joint["pipeline"]["timed_sources"].append("shared")
        rejected = self.build(computation_sources=declarations)["report"]["rejected"]
        self.assertTrue(any("duplicate" in row["reason"] for row in rejected))

    def test_missing_storage_dependency_and_cycles_never_become_free(self):
        self.storage.pop("b")
        result = self.build(candidate_dependencies={"a": ["b"]})
        self.assertEqual(result["report"]["coverage"]["measured_alternatives"], 0)
        self.assertTrue(all("storage" in r["reason"].lower() for r in result["report"]["rejected"]))
        with self.assertRaisesRegex(ValueError, "cycle"):
            self.build(candidate_dependencies={"a": ["b"], "b": ["a"]})

    def test_cli_writes_a_selectable_profile(self):
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            for key, value in (("enumeration", self.enumeration), ("measurements", self.measurements), ("storage", self.storage)):
                (folder / (key + ".json")).write_text(json.dumps(value))
            status = runtime.main(["--enumeration", str(folder / "enumeration.json"), "--measurements",
                                   str(folder / "measurements.json"), "--storage", str(folder / "storage.json"),
                                   "--budget-bytes", "200", "--output", str(folder / "output")])
            self.assertEqual(status, 0)
            evaluation = json.loads((folder / "output/evaluation.json").read_text())
            self.assertEqual(optimize(evaluation["problem"])["objective"], "4/25")


if __name__ == "__main__":
    unittest.main()
