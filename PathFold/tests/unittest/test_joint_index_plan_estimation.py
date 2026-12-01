"""Joint rewrite -> batched real planning -> cost profile -> selection checks."""

import copy
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from myscripts import estimate_bi_index_costs as model
from myscripts import estimate_joint_index_plans as joint
from myscripts.evaluate_index_candidates import cost_profile_template, evaluate_cost_profile
from myscripts.index_selection import optimize


ROOT = Path(__file__).resolve().parents[2]
PROBE = Path(os.environ.get("INDEX_QUERY_ESTIMATOR", ROOT / "build/examples/cpp/estimate_index_queries"))
SPEC = importlib.util.spec_from_file_location("joint_renderer_fixture", Path(__file__).with_name("test_rewrite_index_query.py"))
fixture_module = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(fixture_module)


def enumeration_fixture():
    query, uses, _, candidates = fixture_module.count_fixture()
    for cid, candidate in candidates.items():
        candidate["definition_key"] = cid
        candidate["logical_definition_key"] = cid
    for use in uses:
        use["definitions"] = list(use["candidate_ids"])
    return {"input": {"queries": [{"id": "test", "cypher": query, "executions": [{"count": 8}]}],
                       "history_metadata": {"arrival_summary": {"window_count": 4, "window_seconds": 1}}},
            "candidates": list(candidates.values()), "uses": uses,
            "coverage": [{"source": f"test/0/{i}"} for i in range(3)]}


def catalog_fixture():
    vertices = []
    for i, label in enumerate(("Person", "Message", "Tag")):
        props = [{"property_id": 0, "property_name": "id", "property_type": model.yaml_type("INT64")}]
        if label == "Tag":
            props.append({"property_id": 1, "property_name": "name", "property_type": model.yaml_type("STRING")})
        vertices.append({"type_id": i, "type_name": label, "properties": props, "primary_keys": ["id"]})
    relations = [("LIKES", "Person", "Message", 1000), ("REPLYOF", "Message", "Message", 2000),
                 ("HASTAG", "Message", "Tag", 200), ("CREATOR", "Message", "Person", 100)]
    edges = [{"type_id": i, "type_name": rel, "properties": [], "vertex_type_pair_relations": [
        {"source_vertex": source, "destination_vertex": target, "relation": "MANY_TO_MANY"}]}
        for i, (rel, source, target, _) in enumerate(relations)]
    stats = {"vertex_type_statistics": [{"type_id": i, "type_name": label, "count": count}
        for i, (label, count) in enumerate((("Person", 20), ("Message", 100), ("Tag", 3)))],
        "edge_type_statistics": [{"type_id": i, "type_name": rel, "vertex_type_pair_statistics": [
            {"source_vertex": source, "destination_vertex": target, "count": count}]}
            for i, (rel, source, target, count) in enumerate(relations)]}
    return {"name": "joint_integration", "schema": {"vertex_types": vertices, "edge_types": edges}}, stats


class SemanticPreparationTests(unittest.TestCase):
    @staticmethod
    def presence_fixture(repeated=True):
        from tests.unittest.test_generated_query_normalization import product_count_fixture
        query, uses, accesses, candidates, _ = product_count_fixture(repeated=repeated)
        enumeration = {'input': {'queries': [{'id': 'q', 'cypher': query, 'executions': [{'count': 17}]}]},
                       'candidates': list(candidates.values()), 'uses': uses, 'coverage': [{'source': 'q/0/0'}]}
        return enumeration, candidates, accesses

    def test_filter_variants_are_independently_priced_with_unchanged_usage_and_frequency(self):
        for repeated in (False, True):
            with self.subTest(repeated=repeated):
                enumeration, candidates, accesses = self.presence_fixture(repeated)
                before = copy.deepcopy(enumeration)
                prepared = joint.prepare_joint_jobs(enumeration, candidates, accesses, {'q': {'work': 100}},
                    max_views=len(candidates), max_plans=10)
                self.assertEqual(enumeration, before)
                self.assertEqual(len(prepared['jobs']), 4)
                self.assertEqual(len(prepared['pending_plans']), 4)
                self.assertEqual(len({p['id'] for p in prepared['pending_plans']}), 4)
                self.assertEqual(len({p['evidence']['components'][0]['job_id'] for p in prepared['pending_plans']}), 4)
                first = prepared['pending_plans'][0]
                for plan in prepared['pending_plans']:
                    for field in ('requires', 'explicit_views', 'read_use_count', 'usage_ids'):
                        self.assertEqual(plan[field], first[field])
                    self.assertEqual(plan['read_use_count'], 2)
                    self.assertEqual(plan['evidence']['use_indices'], [0])
                    self.assertNotIn('cost', plan)
                # Distinct complete-query costs must survive the batching step;
                # the filtered minimum cannot overwrite its parent or be lost.
                prices = {j['id']: value for j, value in zip(prepared['jobs'], [80, 10, 30, 20])}
                raw = {'complete': True, 'queries': [{'id': j['id'], 'ok': True} for j in prepared['jobs']]}
                result = joint.price_joint_jobs(prepared, raw, {}, None,
                                                lambda plan, *_: {'work': prices[plan['id']]})
                self.assertFalse(result['failed_plans'])
                self.assertEqual(sorted(p['cost'] for p in result['alternatives']), [10, 20, 30, 80])
                best = min(result['alternatives'], key=lambda p: p['cost'])
                proof = best['evidence']['rewrites'][0]['rewrite']['zero_weight_presence_variant']
                self.assertEqual(proof['retained_reads'], [{'source': 'q/0/0', 'read_index': 0}])

    def test_final_plan_limit_reports_omitted_filter_variants_and_avoids_unused_jobs(self):
        enumeration, candidates, accesses = self.presence_fixture()
        prepared = joint.prepare_joint_jobs(enumeration, candidates, accesses, max_plans=2)
        self.assertEqual(len(prepared['jobs']), 2)
        self.assertEqual(len(prepared['pending_plans']), 2)
        details = prepared['queries']['q']
        self.assertTrue(details['truncated'])
        self.assertFalse(details['generation_complete'])
        self.assertEqual(details['counts']['unemitted_physical_filter_variants'], 2)
        self.assertIn('max_plans_physical_filter_variants', details['truncation_reasons'])

    def test_generation_does_not_require_or_invent_baseline_costs(self):
        enumeration = enumeration_fixture()
        _, _, accesses, _ = fixture_module.count_fixture()
        candidates = {candidate['id']: candidate for candidate in enumeration['candidates']}
        result = joint.prepare_joint_jobs(enumeration, candidates, accesses)
        self.assertTrue(result['planning_only'])
        self.assertEqual(result['missing_baselines'], {'test': ['test']})
        self.assertEqual(len(result['pending_plans']), 3)
        self.assertTrue(result['jobs'])
        for plan in result['pending_plans']:
            self.assertIsNone(plan['baseline'])
            self.assertNotIn('cost', plan)

    def test_explicit_missing_cost_input_keeps_existing_pricing_failure_behavior(self):
        enumeration = enumeration_fixture()
        result = joint.prepare_joint_jobs(enumeration, {}, {}, {})
        self.assertFalse(result['planning_only'])
        self.assertEqual(result['missing_baselines'], {'test': ['test']})
        self.assertEqual(result['pending_plans'], [])


@unittest.skipUnless(PROBE.is_file(), "Build estimate_index_queries for real metadata-planning integration")
class JointRealPlanningTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import yaml
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        folder = Path(cls.tmp.name)
        cls.folder = folder
        cls.enumeration = enumeration_fixture()
        schema, stats = catalog_fixture()
        cls.candidates = {c["id"]: c for c in cls.enumeration["candidates"]}
        schema_path, stats_path = folder / "base.yaml", folder / "base.json"
        cls.schema_path, cls.stats_path = schema_path, stats_path
        schema_path.write_text(yaml.safe_dump(schema, sort_keys=False))
        stats_path.write_text(json.dumps(stats))
        raw = model.run_probe(PROBE, {"schema": str(schema_path), "stats_path": str(stats_path),
            "queries": [{"id": "baseline:test", "cypher": cls.enumeration["input"]["queries"][0]["cypher"]}]},
            folder, "baseline")
        cls.baselines = {row["id"]: row for row in raw["queries"]}
        baseline = cls.baselines["baseline:test"]
        if not baseline.get("ok"):
            raise AssertionError(baseline)
        estimates = {"test": model.estimate_plan(baseline, cls.enumeration["input"]["queries"][0]["cypher"],
                                                 model.Statistics(stats))}
        virtual_schema, virtual_stats, accesses, failures = joint.virtual_catalog(
            schema, stats, cls.candidates, {cid: {"estimated_materialized_rows": 100} for cid in cls.candidates},
            model.key_labels, model.yaml_type)
        if failures:
            raise AssertionError(failures)
        cls.prepared = joint.prepare_joint_jobs(cls.enumeration, cls.candidates, accesses, estimates,
                                                baseline_plans=cls.baselines)
        if len(cls.prepared["pending_plans"]) != 3:
            raise AssertionError(cls.prepared)
        virtual_schema_path, virtual_stats_path = folder / "virtual.yaml", folder / "virtual.json"
        cls.virtual_schema_path, cls.virtual_stats_path = virtual_schema_path, virtual_stats_path
        virtual_schema_path.write_text(yaml.safe_dump(virtual_schema, sort_keys=False))
        virtual_stats_path.write_text(json.dumps(virtual_stats))
        cls.raw = model.run_probe(PROBE, {"schema": str(virtual_schema_path), "stats_path": str(virtual_stats_path),
                                         "queries": cls.prepared["jobs"]}, folder, "joint")
        cls.statistics = model.Statistics(virtual_stats)
        cls.priced = joint.price_joint_jobs(cls.prepared, cls.raw, cls.baselines, cls.statistics, model.estimate_plan)
        cls.baseline_work = estimates["test"]["work"]

    def test_real_renderer_and_batch_probe_generate_complete_multi_view_costs_for_selector(self):
        self.assertFalse(self.priced["failed_plans"], self.priced["failed_plans"])
        self.assertEqual(len(self.priced["alternatives"]), 3)
        multiple = next(p for p in self.priced["alternatives"] if len(p["explicit_views"]) == 2)
        self.assertEqual(multiple["requires"], ["likes", "replies"])
        self.assertEqual(multiple["read_use_count"], 2)
        self.assertEqual(len(multiple["evidence"]["components"]), 1)
        jid = multiple["evidence"]["components"][0]["job_id"]
        complete_query = next(job["cypher"] for job in self.prepared["jobs"] if job["id"] == jid)
        self.assertIn("likeCount", complete_query)
        self.assertIn("replyCount", complete_query)
        self.assertEqual(multiple["cost"], self.priced["component_estimates"][jid]["work"])
        self.assertTrue(all("cost" not in p for p in self.prepared["pending_plans"]))
        self.assertTrue(multiple["evidence"]["full_query_replanned"])
        self.assertTrue(all(rewrite["rewrite"]["full_query_replanned"]
                            for rewrite in multiple["evidence"]["rewrites"]))
        self.assertTrue(all(rewrite["rewrite"]["full_query_replanned"] is False
                            for pending in self.prepared["pending_plans"]
                            for rewrite in pending["evidence"]["rewrites"]))

        profile = cost_profile_template(self.enumeration, "query_only")
        profile.update(cost_unit=model.UNIT, budget_bytes=2000, conflict_policy="separate physical fields",
                       assumptions={"storage_additive": True}, plan_generation=self.priced["plan_generation"],
                       context={"id": "real-tiny-planner", "dataset": "tiny synthetic metadata",
                                "parameter_distribution": "fixed query", "resources": "serial row-work proxy",
                                "cost_model": model.MODEL})
        def quantity(value, unit=model.UNIT):
            return {"value": str(value), "unit": unit, "evidence": "estimated", "context_id": "real-tiny-planner",
                    "provenance": "Actual full-query compiler planning on explicit tiny metadata; not measured latency"}
        profile["query_costs"]["test"] = {"baseline": quantity(self.baseline_work), "alternatives": [
            {"id": row["id"], "requires": row["requires"], "explicit_views": row["explicit_views"],
             "read_use_count": row["read_use_count"], "cost": quantity(row["cost"])}
            for row in self.priced["alternatives"]]}
        for cid in self.candidates:
            profile["candidate_costs"][cid]["storage"] = quantity(1000, "bytes")
        evaluation = evaluate_cost_profile(self.enumeration, profile)
        self.assertEqual(evaluation["status"], "ready", evaluation.get("missing_cost_data"))
        result = optimize(evaluation["problem"], max_nodes=100)
        expected = 2 * max([0] + [self.baseline_work - row["cost"] for row in self.priced["alternatives"]])
        self.assertEqual(result["objective"], str(expected))
        self.assertTrue(result["optimal"])

    def test_missing_batch_job_is_unknown_and_never_zero_cost(self):
        multiple = next(p for p in self.prepared["pending_plans"] if p["read_use_count"] == 2)
        missing = multiple["evidence"]["components"][0]["job_id"]
        partial = {"complete": False, "queries": [row for row in self.raw["queries"] if row["id"] != missing]}
        result = joint.price_joint_jobs(self.prepared, partial, self.baselines, self.statistics, model.estimate_plan)
        self.assertEqual(len(result["alternatives"]), 2)
        self.assertFalse(any(p["id"] == multiple["id"] for p in result["alternatives"]))
        self.assertIn("Planning did not finish", result["component_errors"][missing])
        self.assertFalse(result["plan_generation"]["complete"])
        self.assertFalse(result['coverage']['cost_coverage']['complete'])

    def test_candidate_truncation_survives_successful_real_plan_pricing(self):
        prepared = copy.deepcopy(self.prepared)
        prepared['candidate_generation'] = {'complete': False, 'truncated': True,
            'reasons': ['max_candidates'], 'upstream': {'query_search': [{'query': 'test', 'truncated': True}]}}
        result = joint.price_joint_jobs(prepared, self.raw, self.baselines, self.statistics, model.estimate_plan)
        self.assertTrue(result['coverage']['plan_generation']['complete'])
        self.assertTrue(result['coverage']['cost_coverage']['complete'])
        self.assertFalse(result['plan_generation']['complete'])
        self.assertTrue(result['plan_generation']['truncated'])
        self.assertEqual(result['coverage']['candidate_generation'], prepared['candidate_generation'])

    def test_undeclared_candidate_search_is_unknown_after_successful_pricing(self):
        self.assertTrue(self.priced['coverage']['cost_coverage']['complete'])
        self.assertIsNone(self.priced['coverage']['candidate_generation']['complete'])
        self.assertIsNone(self.priced['coverage']['coverage_summary']['complete'])

    def test_changed_public_output_names_or_types_reject_complete_plan(self):
        changed = copy.deepcopy(self.raw)
        changed["queries"][0]["columns"][0]["name"] = "wrong_public_name"
        result = joint.price_joint_jobs(self.prepared, changed, self.baselines, self.statistics, model.estimate_plan)
        self.assertIn("output names/types differ", result["component_errors"][changed["queries"][0]["id"]])
        self.assertFalse(result["plan_generation"]["complete"])

    def test_shared_query_part_registry_renders_the_same_joint_jobs(self):
        enumeration = copy.deepcopy(self.enumeration)
        enumeration["query_parts"] = {}
        for use in enumeration["uses"]:
            enumeration["query_parts"][use["source"]] = use.pop("query_part")
            use["query_part_ref"] = use["source"]
        # Use the same real rewrite/planning baseline; the shared registry is
        # only a serialization change and must not change the complete jobs.
        schema, stats = catalog_fixture()
        _, _, accesses, _ = joint.virtual_catalog(schema, stats, self.candidates,
            {cid: {"estimated_materialized_rows": 100} for cid in self.candidates}, model.key_labels, model.yaml_type)
        prepared = joint.prepare_joint_jobs(enumeration, self.candidates, accesses,
            {"test": {"work": self.baseline_work}}, baseline_plans=self.baselines)
        self.assertEqual(prepared["jobs"], self.prepared["jobs"])
        for absent_inline in (None, {}):
            with self.subTest(absent_inline=absent_inline):
                mixed = copy.deepcopy(enumeration)
                for use in mixed["uses"]:
                    use["query_part"] = absent_inline
                hydrated = joint.prepare_joint_jobs(mixed, self.candidates, accesses,
                    {"test": {"work": self.baseline_work}}, baseline_plans=self.baselines)
                self.assertEqual(hydrated["jobs"], self.prepared["jobs"])

    def test_one_physical_view_read_in_two_stages_is_charged_by_whole_query_not_two_singleton_gains(self):
        enumeration = copy.deepcopy(self.enumeration)
        query = enumeration["input"]["queries"][0]
        query["cypher"] = query["cypher"].replace("[:REPLYOF]-(reply:Message)", "[:LIKES]-(reply:Person)")
        second = enumeration["uses"][1]
        second["candidate_ids"] = second["definitions"] = ["likes"]
        second["query_part"]["nodes"][-1]["labels"] = ["Person"]
        second["query_part"]["relationships"][-1]["types"] = ["LIKES"]
        raw_baseline = model.run_probe(PROBE, {"schema": str(self.schema_path), "stats_path": str(self.stats_path),
            "queries": [{"id": "baseline:test", "cypher": query["cypher"]}]}, self.folder, "repeated-baseline")
        baseline = {row["id"]: row for row in raw_baseline["queries"]}
        self.assertTrue(baseline["baseline:test"]["ok"], baseline)
        schema, stats = catalog_fixture()
        _, _, accesses, _ = joint.virtual_catalog(schema, stats, self.candidates,
            {cid: {"estimated_materialized_rows": 100} for cid in self.candidates}, model.key_labels, model.yaml_type)
        work = model.estimate_plan(baseline["baseline:test"], query["cypher"], model.Statistics(stats))
        prepared = joint.prepare_joint_jobs(enumeration, self.candidates, accesses, {"test": work},
                                             baseline_plans=baseline, max_views=1)
        repeated = next(p for p in prepared["pending_plans"] if p["read_use_count"] == 2)
        self.assertEqual(repeated["requires"], ["likes"])
        self.assertEqual(repeated["explicit_views"], ["likes"])
        raw = model.run_probe(PROBE, {"schema": str(self.virtual_schema_path),
            "stats_path": str(self.virtual_stats_path), "queries": prepared["jobs"]}, self.folder, "repeated-joint")
        result = joint.price_joint_jobs(prepared, raw, baseline, self.statistics, model.estimate_plan)
        self.assertFalse(result["failed_plans"], result["failed_plans"])
        priced = next(p for p in result["alternatives"] if p["read_use_count"] == 2)
        jid = priced["evidence"]["components"][0]["job_id"]
        self.assertEqual(priced["cost"], result["component_estimates"][jid]["work"])
        self.assertEqual(result["multi_view_plans"], 0)


class ProducerAndRefreshTests(unittest.TestCase):
    def test_nested_shared_producers_are_topological_but_select_work_cannot_price_requests(self):
        enumeration = enumeration_fixture()
        business = enumeration["input"]["queries"][0]
        business["computation_source_query_ids"] = ["a", "b", "a"]
        sources = [{"id": key, "role": "computation_source", "cypher": "RETURN 1",
                    "depends_on": dependencies, "executions": [], "workload_query_ids": ["test"]}
                   for key, dependencies in (("shared", []), ("a", ["shared"]), ("b", ["shared"]))]
        enumeration["input"]["queries"].extend(sources)
        queries = {q["id"]: q for q in enumeration["input"]["queries"]}
        self.assertEqual(joint.query_source_closure(queries, "test"), ["shared", "a", "b"])
        _, _, access, candidates = fixture_module.count_fixture()
        for cid, c in candidates.items():
            c["definition_key"] = cid
        work = {"test": {"work": 100}, "shared": {"work": 7}, "a": {"work": 11}, "b": {"work": 13}}
        prepared = joint.prepare_joint_jobs(enumeration, candidates, access, work)
        self.assertEqual(prepared["pending_plans"], [])
        self.assertEqual(prepared['jobs'], [])
        self.assertEqual(prepared['unpriced_pipeline_queries']['test']['source_ids'], ['shared', 'a', 'b'])
        self.assertIsNone(prepared['unpriced_pipeline_queries']['test']['baseline_cost'])
        raw = {"queries": [{"id": job["id"], "ok": True} for job in prepared["jobs"]]}
        # Keep this isolated arithmetic assertion small; complete rendering and
        # real cost planning are exercised above, not mocked in the main chain.
        priced = joint.price_joint_jobs(prepared, raw, {}, None, lambda *_: {"work": 5})
        self.assertEqual(priced['alternatives'], [])
        queries["shared"]["depends_on"] = ["a"]
        with self.assertRaisesRegex(ValueError, "Cyclic"):
            joint.query_source_closure(queries, "test")
        queries["shared"]["depends_on"] = ["missing"]
        with self.assertRaisesRegex(ValueError, "Unknown"):
            joint.query_source_closure(queries, "test")

    def test_consumer_prefix_cannot_claim_unmeasured_producer_savings(self):
        enumeration = enumeration_fixture()
        enumeration['input']['queries'][0]['computation_source_query_ids'] = ['producer']
        enumeration['input']['queries'].append({'id': 'producer', 'role': 'computation_source',
                                                'depends_on': [], 'cypher': 'RETURN 1'})
        use = copy.deepcopy(enumeration['uses'][0])
        use.update(scope='prefix', replaced_through_part=int(use['source'].rsplit('/', 1)[-1]),
                   residual_query='RETURN key_0')
        enumeration['uses'] = [use]
        candidates = {c['id']: c for c in enumeration['candidates']}
        def must_not_render(*args, **kwargs):
            raise AssertionError('Unknown physical pipeline cost must reject before pricing/rendering')
        prepared = joint.prepare_joint_jobs(enumeration, candidates, {},
                        {'test': {'work': 100}, 'producer': {'work': 1000}}, renderer=must_not_render)
        self.assertEqual(prepared['pending_plans'], [])
        self.assertEqual(prepared['jobs'], [])
        self.assertTrue(prepared['queries']['test']['unsupported'])
        self.assertIsNone(prepared['unpriced_pipeline_queries']['test']['baseline_cost'])

    def test_legacy_pipeline_pending_records_cannot_be_priced_from_select_work(self):
        enumeration = enumeration_fixture()
        _, _, access, candidates = fixture_module.count_fixture()
        for cid, candidate in candidates.items():
            candidate['definition_key'] = cid
        prepared = joint.prepare_joint_jobs(enumeration, candidates, access, {'test': {'work': 100}})
        raw = {'queries': [{'id': job['id'], 'ok': True} for job in prepared['jobs']]}
        for variant in ('source_component', 'prefix_removed_sources'):
            changed = copy.deepcopy(prepared)
            for pending in changed['pending_plans']:
                if variant == 'source_component':
                    pending['evidence']['components'].insert(0, {'owner': 'producer', 'baseline_work': 1000})
                else:
                    pending['evidence']['source_stages_supplied_by_retained_producers'] = ['producer']
            result = joint.price_joint_jobs(changed, raw, {}, None, lambda *_: {'work': 5})
            self.assertEqual(result['alternatives'], [])
            self.assertEqual(len(result['failed_plans']), 3)
            self.assertTrue(all('SELECT work' in row['reasons'][0] for row in result['failed_plans']))

    def test_missing_nested_source_baseline_prevents_pipeline_proposals(self):
        enumeration = enumeration_fixture()
        enumeration["input"]["queries"][0]["computation_source_query_ids"] = ["source"]
        enumeration["input"]["queries"].append({"id": "source", "role": "computation_source",
                                                 "depends_on": [], "cypher": "RETURN 1"})
        prepared = joint.prepare_joint_jobs(enumeration,
            {c["id"]: c for c in enumeration["candidates"]}, {}, {"test": {"work": 10}})
        self.assertEqual(prepared["jobs"], [])
        self.assertEqual(prepared["missing_baselines"], {"test": ["source"]})

    def test_refresh_legacy_export_upgrades_views_metadata_and_invalidates_changed_engine(self):
        legacy = {"input": {"queries": [], "limits": {"views": 1}}, "candidates": [],
                  "uses": [{"scope": "local", "source": "q/0/0"}]}
        original = copy.deepcopy(legacy)
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            engine = folder / "enumerator"
            engine.write_text("fixture executable placeholder")
            def generate(command, **_):
                prepared = Path(command[command.index("--prepared") + 1])
                output = Path(command[command.index("--output") + 1])
                job = json.loads(prepared.read_text())
                output.joinpath("result.json").write_text(json.dumps({"input": job, "candidates": [],
                    "uses": [], "query_parts": {"q/0/0": {"nodes": []}}}))
            with patch.object(model.subprocess, "run", side_effect=generate) as run:
                refreshed = model.refresh_enumeration(legacy, engine, folder, 3, reuse=True)
                self.assertEqual(refreshed["input"]["limits"]["views"], 3)
                self.assertIn("query_parts", refreshed)
                self.assertEqual(legacy, original)
                self.assertEqual(run.call_count, 1)
                model.refresh_enumeration(legacy, engine, folder, 3, reuse=True)
                self.assertEqual(run.call_count, 1)
                timestamp = engine.stat().st_mtime_ns + 1000000
                os.utime(engine, ns=(timestamp, timestamp))
                model.refresh_enumeration(legacy, engine, folder, 3, reuse=True)
                self.assertEqual(run.call_count, 2)
                self.assertIs(model.refresh_enumeration(refreshed, folder / "absent", folder, 3), refreshed)

    def test_partial_registry_refreshes_every_missing_local_reference_including_default_scope(self):
        base = {"input": {"queries": [], "limits": {"views": 3}}, "candidates": [],
                "uses": [{"scope": "local", "source": "q/0/0", "query_part_ref": "q/0/0"},
                         {"source": "q/0/1", "query_part_ref": "q/0/1"}],
                "query_parts": {"q/0/0": {"nodes": []}}}
        variants = [base, copy.deepcopy(base), copy.deepcopy(base)]
        variants[1]["query_parts"]["q/0/1"] = {}  # Empty is not a valid stage payload.
        variants[2]["query_parts"]["q/0/1"] = {"nodes": []}
        variants[2]["uses"][1]["query_part_ref"] = "missing-reference"
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            engine = folder / "enumerator"
            engine.write_text("fixture executable placeholder")
            def generate(command, **_):
                prepared = Path(command[command.index("--prepared") + 1])
                output = Path(command[command.index("--output") + 1])
                output.joinpath("result.json").write_text(json.dumps({
                    "input": json.loads(prepared.read_text()), "candidates": [], "uses": [],
                    "query_parts": {"q/0/0": {"nodes": []}, "q/0/1": {"nodes": []}}}))
            for index, partial in enumerate(variants):
                with self.subTest(index=index):
                    original = copy.deepcopy(partial)
                    with patch.object(model.subprocess, "run", side_effect=generate) as run:
                        refreshed = model.refresh_enumeration(partial, engine, folder / str(index), 3)
                    self.assertEqual(run.call_count, 1)
                    self.assertIn("joint_planning_refresh", refreshed)
                    self.assertEqual(partial, original)
            with self.assertRaisesRegex(ValueError, "updated enumeration"):
                model.refresh_enumeration(base, folder / "missing-engine", folder, 3)

    def test_complete_mixed_inline_and_reference_metadata_does_not_need_refresh(self):
        complete = {"input": {"queries": [], "limits": {"views": 3}}, "candidates": [],
                    "uses": [{"source": "q/0/0", "query_part": {"nodes": []}},
                             {"source": "q/0/1", "query_part_ref": "stage-one"},
                             {"source": "q/0/2"},
                             {"scope": "prefix", "source": "q/0/3"}],
                    "query_parts": {"stage-one": {"nodes": []}, "q/0/2": {"nodes": []}}}
        with tempfile.TemporaryDirectory() as tmp, patch.object(model.subprocess, "run") as run:
            self.assertIs(model.refresh_enumeration(complete, Path(tmp) / "missing-engine", tmp, 3), complete)
            run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
