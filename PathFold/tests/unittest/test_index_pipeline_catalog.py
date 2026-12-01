"""Producer timings, weight validity and consumer-only costs must stay distinct."""
import json
from pathlib import Path
import tempfile
import unittest

from myscripts import index_pipeline_catalog as pipeline
from myscripts.manual_index_catalog import runtime_markers


class PipelineCatalogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalog = pipeline.make_pipeline_catalog()

    def test_two_contracts_keep_producer_outside_consumer_only_without_zero_cost(self):
        self.assertEqual(set(self.catalog["contracts"]), {"full_request", "consumer_only"})
        for item in self.catalog["pipelines"].values():
            full = item["contracts"]["full_request"]
            consumer = item["contracts"]["consumer_only"]
            self.assertEqual(full["baseline"]["timed_stages"], ["original_producer_update", "baseline_consumer"])
            self.assertEqual(consumer["baseline"]["timed_stages"], ["baseline_consumer"])
            self.assertIsNone(full["baseline"]["cost_seconds"])
            self.assertIsNone(consumer["baseline"]["cost_seconds"])
            self.assertEqual(full["manual"]["admission_status"], "unknown_until_full_weight_and_parameter_result_validation")
            self.assertIn("SET knows.", item["producer"]["original_update_query"])
            self.assertIn("compute_only_diagnostic", item["producer"]["read_only_cost_scope"])

    def test_corrected_bi15_preserves_root_eligibility_and_still_requires_validation(self):
        item = self.catalog["pipelines"]["bi15a"]
        self.assertIn("CONTAINEROF", item["producer"]["read_only_query"])
        self.assertTrue(any("CONTAINEROF" in command for command in item["manual_materialization"]["commands"]))
        correction, = item["manual_materialization"]["semantic_corrections"]
        self.assertNotIn("CONTAINEROF", correction["original_build_statement"])
        self.assertEqual(correction["id"], "bi15_preserve_root_forum_eligibility")
        self.assertEqual(item["manual_materialization"]["weight_equivalence"], "unknown")
        self.assertIn("eligibility", item["manual_materialization"]["semantic_risk"])
        self.assertIn("reply_interactions_without_unique_eligible_forum", item["validation"]["probes"])
        self.assertIn("OPTIONAL MATCH", item["consumers"]["baseline"])
        self.assertIn("OPTIONAL MATCH", item["consumers"]["manual"])
        self.assertIn("THEN -1.0", item["consumers"]["manual"])
        self.assertIn("WSHORTEST(`bi15_weight`)", item["consumers"]["manual"])

    def test_all_builds_are_parameter_independent_and_manual_dependencies_are_complete(self):
        expected = {
            "bi15a": ["M-knows_bi15_weight"],
            "bi19a": ["M-knows_reply_fwd", "M-knows_reply_rev", "M-knows_bi19_weight"],
            "bi20": ["M-knows_bi20_weight"],
        }
        for name, item in self.catalog["pipelines"].items():
            self.assertEqual(item["manual_materialization"]["build_order"], expected[name])
            commands = list(item["manual_materialization"]["commands"])
            commands += item["validation"]["reference_commands"]
            commands += list(item["producer"]["baseline_build"].values())
            for text in commands:
                self.assertFalse(runtime_markers(text))
            self.assertNotIn("LIMIT", item["validation"]["probes"]["complete_weight_rows"])
            self.assertTrue(item["validation"]["complete_export_required"])

    def test_runtime_binding_changes_consumers_without_specializing_producers(self):
        item = self.catalog["pipelines"]["bi15a"]
        first = pipeline.instantiate_pipeline(item, {"person1Id": 1, "person2Id": 2})
        second = pipeline.instantiate_pipeline(item, {"person1Id": 3, "person2Id": 4})
        self.assertEqual(first["producer"], second["producer"])
        self.assertNotEqual(first["consumers"]["manual"], second["consumers"]["manual"])
        self.assertFalse(runtime_markers(first["consumers"]["baseline"]))
        self.assertEqual(item["manual_materialization"]["weight_equivalence"], "unknown")

    def test_full_request_job_keeps_original_update_inside_each_timed_sample(self):
        item = self.catalog['pipelines']['bi15a']
        parameters = {'person1Id': 1, 'person2Id': 2}
        full = pipeline.pipeline_request_job(item, parameters, contract_id='full_request',
                                             arm='baseline', query_id='original')
        self.assertEqual(full['online_commands'], [item['producer']['original_update_query']])
        self.assertFalse(runtime_markers(full['cypher']))
        self.assertEqual(full['timed_stages'], ['original_producer_update', 'baseline_consumer'])
        for contract, arm in [('full_request', 'manual'), ('consumer_only', 'baseline'),
                              ('consumer_only', 'manual')]:
            job = pipeline.pipeline_request_job(item, parameters, contract_id=contract,
                                                arm=arm, query_id=contract + arm)
            self.assertFalse(job['online_commands'])
            self.assertFalse(job['prerequisites_verified'])
            self.assertEqual(len(job['timed_stages']), 1)
        with self.assertRaisesRegex(ValueError, 'Unknown pipeline'):
            pipeline.pipeline_request_job(item, parameters, contract_id='compute_only',
                                          arm='baseline', query_id='bad')

    def test_audit_reference_does_not_alias_overwritten_manual_weight(self):
        for name in ("bi19a", "bi20"):
            item = self.catalog["pipelines"][name]
            original = item["producer"]["original_property"]
            self.assertEqual(original, item["manual_materialization"]["output_property"])
            reference = item["validation"]["reference_property"]
            self.assertNotEqual(reference, original)
            consumer = item["consumers"]["validation_reference"]
            self.assertIn("WSHORTEST(`" + reference + "`)", consumer)
            self.assertIn("r.`" + reference + "` <> 10000000000000.0", consumer)
            self.assertIn("separate owned clones", item["clone_policy"])

    def test_weight_replacement_ignores_literals_comments_and_output_aliases(self):
        source = "MATCH(a)-[p:R* WSHORTEST(weight)]-(b) WHERE p.weight>0 RETURN 'weight' AS weight // p.weight"
        result = pipeline.replace_weight_property(source, "weight", "audit_weight")
        self.assertIn("WSHORTEST(`audit_weight`)", result)
        self.assertIn("p.`audit_weight`>0", result)
        self.assertIn("'weight' AS weight // p.weight", result)

    def test_manifest_hash_drift_is_rejected(self):
        manifest_path = Path(self.catalog["manifest"])
        manifest = json.loads(manifest_path.read_text())
        manifest["templates"]["bi15a"]["sha256"] = "0" * 64
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "manifest.json"
            path.write_text(json.dumps(manifest))
            with self.assertRaisesRegex(ValueError, "Source hash drift"):
                pipeline.make_pipeline_catalog(manifest_path=path)


class WeightValidationTests(unittest.TestCase):
    def test_complete_exact_endpoint_comparison_accepts_order_changes(self):
        original = [[1, 2, 0.5], [2, 1, 1.0], [3, 4, 10000000000000.0]]
        result = pipeline.compare_weight_rows(original, list(reversed(original)), complete=True, expected_edge_count=3)
        self.assertEqual(result["status"], "passed")
        self.assertEqual(result["mismatch_count"], 0)
        self.assertEqual(result["original_sha256"], result["manual_sha256"])

    def test_truncated_and_empty_exports_remain_unknown(self):
        self.assertEqual(pipeline.compare_weight_rows([[1, 2, 1.0]], [[1, 2, 1.0]])["status"], "unknown")
        self.assertEqual(pipeline.compare_weight_rows([], [], complete=True, expected_edge_count=0)["status"], "unknown")
        self.assertEqual(pipeline.compare_weight_rows([[1, 2, 1.0]], [[1, 2, 1.0]], complete=True)["status"], "unknown")
        self.assertEqual(pipeline.compare_weight_rows([[1, 2, 1.0]], [[1, 2, 1.0]], complete=True, expected_edge_count=2)["status"], "failed")

    def test_endpoint_differences_and_small_weight_mismatches_rejected(self):
        original = [[1, 2, 0.5], [2, 3, 1.0]]
        for alternative in ([[1, 2, 0.5000000001], [2, 3, 1.0]], [[1, 2, 0.5]], [[1, 2, 0.5], [3, 2, 1.0]]):
            with self.subTest(alternative=alternative):
                self.assertEqual(pipeline.compare_weight_rows(original, alternative, complete=True, expected_edge_count=2)["status"], "failed")

    def test_duplicate_missing_nonfinite_and_unfilled_weights_rejected(self):
        original = [[1, 2, 1.0]]
        for alternative in ([[1, 2, 1.0], [1, 2, 1.0]], [[1, 2, None]], [[1, 2, float("nan")]],
                            [[1, 2, -1.0]], [[1, 2, 0.0]], [[1, 2, "1.0"]], [[True, 2, 1.0]]):
            with self.subTest(alternative=alternative):
                self.assertEqual(pipeline.compare_weight_rows(original, alternative, complete=True, expected_edge_count=1)["status"], "failed")


class PipelineCostContractTests(unittest.TestCase):
    def cost(self, value, contract="full_request"):
        return {"contract_id": contract, "value": value, "unit": "seconds"}

    def test_missing_producer_cost_is_unknown_and_never_filled_with_zero(self):
        result = pipeline.validate_stage_costs("full_request", "baseline", {"baseline_consumer": self.cost("0.2")})
        self.assertEqual(result["status"], "unknown")
        self.assertIsNone(result["component_sum_seconds"])
        self.assertEqual(result["missing_stages"], ["original_producer_update"])
        with self.assertRaisesRegex(ValueError, "positive"):
            pipeline.validate_stage_costs("full_request", "baseline",
                                          {"baseline_consumer": self.cost("0.2"), "original_producer_update": self.cost(0)})

    def test_component_sum_is_labelled_and_contracts_cannot_be_mixed(self):
        result = pipeline.validate_stage_costs("full_request", "baseline",
                                              {"baseline_consumer": self.cost("0.2"), "original_producer_update": self.cost("1.3")})
        self.assertEqual(result["component_sum_seconds"], "1.5")
        self.assertIn("end-to-end", result["scope"])
        with self.assertRaisesRegex(ValueError, "another contract"):
            pipeline.validate_stage_costs("consumer_only", "baseline",
                                          {"baseline_consumer": self.cost("0.2", "consumer_only"), "original_producer_update": self.cost("1.3")})
        with self.assertRaisesRegex(ValueError, "exact contract"):
            pipeline.validate_stage_costs("consumer_only", "baseline", {"baseline_consumer": self.cost("0.2")})


if __name__ == "__main__":
    unittest.main()
