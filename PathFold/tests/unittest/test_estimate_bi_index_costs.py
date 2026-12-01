"""Meaningful model, provenance and end-to-end scope tests, without a database."""
import copy
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from myscripts import estimate_bi_index_costs as m
from myscripts.evaluate_index_candidates import evaluate_cost_profile


def node(kind, rows, *children, expression=""):
    return {"type": kind, "cardinality": rows, "expressions": expression, "children": list(children)}


def plan(tree, columns=()):
    return {"ok": True, "cost": 0, "cardinality": tree["cardinality"], "operators": tree,
            "columns": [{"name": name, "type": typ} for name, typ in columns]}


STATS = {"vertex_type_statistics": [{"type_name": "PERSON", "type_id": 0, "count": 10}],
         "edge_type_statistics": [{"type_name": "KNOWS", "type_id": 0,
                                  "vertex_type_pair_statistics": [
                                      {"source_vertex": "PERSON", "destination_vertex": "PERSON", "count": 20}]}],
         "total_vertex_count": 10, "total_edge_count": 20}
SCHEMA = {"schema": {
    "vertex_types": [{"type_name": "PERSON", "type_id": 0, "properties": [], "primary_keys": ["id"]}],
    "edge_types": [{"type_name": "KNOWS", "type_id": 0, "properties": [],
                   "vertex_type_pair_relations": [{"source_vertex": "PERSON", "destination_vertex": "PERSON",
                                                   "relation": "MANY_TO_MANY"}]}]}}
GRAPH_TYPE = "NODE(LABELS(PERSON,))"


def candidate(cid="index", kind=5, carrier="vertex"):
    keys = ["key_0"] if carrier == "vertex" else ["key_0", "key_1"]
    return {"id": cid, "definition_key": cid, "logical_definition_key": cid, "kind": kind, "keys": keys,
            "nodes": [{"binding": x, "labels": ["PERSON"]} for x in keys],
            "columns": [{"type": "DOUBLE"}], "source_query": "MATCH (p:PERSON) RETURN p",
            "storage": {"kind": carrier, "source_labels": ["PERSON"], "destination_labels": ["PERSON"],
                        "relationship_type": "KNOWS", "unique_key": True}}


def provider_fixture():
    c = candidate("producer", carrier="edge")
    c["source_query"] = "MATCH (pA:PERSON)-[:KNOWS]->(pB:PERSON) RETURN pA, pB, 1.0 AS weight"
    source = {"id": "source", "role": "computation_source", "cypher": c["source_query"],
              "workload_query_ids": ["business"], "computation_source_spec": {"catalog_projections": [{
                  "kind": "edge", "relationship_type": "KNOWS", "key_columns": [0, 1], "value_column": 2,
                  "property": "weight", "type": "DOUBLE"}]}}
    use = {"source": "source/0/0", "scope": "prefix", "replaced_through_part": 0,
           "candidate_ids": ["producer"], "definitions": ["producer"], "requires_computation_sources": [],
           "outputs": [{"binding": "pA"}, {"binding": "pB"}, {}],
           "reads": [{"bindings": {"pA": "key_0", "pB": "key_1"}, "columns": {"weight": 0}, "optional": False}],
           "residual_query": "WITH key_0 AS pA, key_1 AS pB, value_0 AS weight RETURN pA, pB, weight"}
    columns = [("pA", GRAPH_TYPE), ("pB", GRAPH_TYPE), ("weight", "DOUBLE")]
    return c, source, use, columns


class WorkModelTest(unittest.TestCase):
    def setUp(self):
        self.stats = m.Statistics(STATS)

    def test_scan_is_not_free_even_when_raw_planner_cost_zero(self):
        result = m.estimate_plan(plan(node("PROJECTION", 10, node("SCAN_NODE_TABLE", 10))),
                                 "MATCH (p:PERSON) RETURN p", self.stats)
        self.assertEqual(result["work"], 20)
        self.assertEqual(result["raw_planner_cost"], 0)

    def test_union_all_adds_corrected_branch_rows_and_work_without_deduplication(self):
        left = node("AGGREGATE", 0, node("SCAN_NODE_TABLE", 0), expression="Group By [], Aggregate [count, ]")
        right = node("SCAN_NODE_TABLE", 7)
        result = m.estimate_plan(plan(node("UNION_ALL", 1, left, right)),
                                 "RETURN count(*) UNION ALL MATCH (p:PERSON) RETURN p", self.stats)
        self.assertEqual(result["rows"], 8)
        self.assertEqual(result["work"], 16)  # aggregate 1 + scan 7 + append 8
        self.assertIn("union_all_sum_of_branch_rows", result["cardinality_corrections"][-1]["reason"])

    def test_left_join_floor_propagates_and_literal_limit_does_not_grow(self):
        tree = node("PROJECTION", 2, node("LIMIT", 2,
                    node("HASH_JOIN", 2, node("SCAN_NODE_TABLE", 100), node("SCAN_NODE_TABLE", 3),
                         expression="Join Type: LEFT"), expression="LIMIT 7"))
        result = m.estimate_plan(plan(tree), "", self.stats)
        self.assertEqual(result["rows"], 7)
        corrected = result["cardinality_corrections"]
        self.assertTrue(any(x["operator"] == "HASH_JOIN" and x["estimated_rows"] == 100 for x in corrected))
        self.assertTrue(any(x["operator"] == "LIMIT" and x["estimated_rows"] == 7 for x in corrected))

    def test_skip_and_nonliteral_limit(self):
        result = m.estimate_plan(plan(node("SKIP", 100, node("SCAN_NODE_TABLE", 10), expression="SKIP 4")),
                                 "", self.stats)
        self.assertEqual(result["rows"], 6)
        with self.assertRaisesRegex(ValueError, "nonliteral"):
            m.estimate_plan(plan(node("LIMIT", 10, node("SCAN_NODE_TABLE", 10), expression="LIMIT $n")),
                            "", self.stats)

    def test_global_group_and_known_graph_group_cap(self):
        scan = node("SCAN_NODE_TABLE", 100)
        global_result = m.estimate_plan(plan(node("AGGREGATE", 100, scan,
                                            expression="Group By [], Aggregate [COUNT(*), ]")), "", self.stats)
        grouped = m.estimate_plan(plan(node("AGGREGATE", 100, scan,
                                         expression="Group By [p, ], Aggregate [COUNT(*), ]")),
                                  "MATCH (p:PERSON) RETURN p, count(*)", self.stats)
        self.assertEqual(global_result["rows"], 1)
        self.assertEqual(grouped["rows"], 10)
        self.assertEqual(grouped["work"], 210)

    def test_unknown_scalar_group_ndv_is_not_invented(self):
        result = m.estimate_plan(plan(node("AGGREGATE", 100, node("SCAN_NODE_TABLE", 100),
                                         expression="Group By [p.name, ], Aggregate [COUNT(*), ]")),
                                 "MATCH (p:PERSON) RETURN p.name, count(*)", self.stats)
        self.assertEqual(result["rows"], 100)

    def test_weighted_shortest_does_not_enumerate_trillions_of_walks(self):
        raw = 10**15
        tree = node("PROJECTION", raw,
                    node("RECURSIVE_EXTEND", raw, node("SCAN_NODE_TABLE", 2), expression="rel=path"))
        result = m.estimate_plan(plan(tree),
                                 "MATCH (a:PERSON)-[path:KNOWS* WSHORTEST (r,x | r.weight) 1..]-(b:PERSON) RETURN b",
                                 self.stats)
        self.assertEqual(result["rows"], 20)
        self.assertEqual(result["work"], 2 + 2 * (10 + 2 * 20) * 4 + 20)
        self.assertEqual(result["raw_planner_rows"], raw)
        with self.assertRaisesRegex(ValueError, "requires KNOWS"):
            m.estimate_plan(plan(tree), "MATCH (a)-[:OTHER* WSHORTEST 1..]-(b) RETURN b", self.stats)

    def test_unknown_operator_rejects_instead_of_zero(self):
        with self.assertRaisesRegex(ValueError, "Unsupported logical operator"):
            m.estimate_plan(plan(node("UNKNOWN", 1)), "", self.stats)


class StorageTest(unittest.TestCase):
    def test_dense_slots_do_not_use_sparse_source_group_count(self):
        stats = m.Statistics(STATS)
        vertex = m.estimate_storage(candidate(), {"rows": 2}, stats)
        edge = m.estimate_storage(candidate(carrier="edge"), {"rows": 2}, stats)
        self.assertEqual(vertex["estimated_materialized_rows"], 2)
        self.assertEqual(vertex["storage_records"], 10)
        self.assertEqual(vertex["estimated_bytes"], 100)
        self.assertEqual(edge["storage_records"], 20)
        self.assertEqual(edge["estimated_bytes"], 200)

    def test_bag_rows_not_capped_by_key_domain(self):
        stats = m.Statistics(STATS)
        bag = m.estimate_storage(candidate(kind=0, carrier="derived_edge"), {"rows": 1000}, stats)
        unique = m.estimate_storage(candidate(kind=1, carrier="derived_edge"), {"rows": 1000}, stats)
        self.assertEqual(bag["storage_records"], 1000)
        self.assertEqual(unique["storage_records"], 100)
        self.assertFalse(bag["group_domain_cap_applied"])


class ProducerTest(unittest.TestCase):
    def test_actual_final_edge_provider_and_negative_cases(self):
        c, source, use, columns = provider_fixture()
        p = plan(node("SCAN_NODE_TABLE", 20), columns)
        self.assertTrue(m.final_source_provider(c, use, source, p, p, 0))
        self.assertFalse(m.final_source_provider(c, use, source, p, p, 1))
        derived = copy.deepcopy(c)
        derived["storage"]["kind"] = "derived_edge"
        self.assertFalse(m.final_source_provider(derived, use, source, p, p, 0))
        swapped = copy.deepcopy(use)
        swapped["reads"][0]["bindings"] = {"pA": "key_1", "pB": "key_0"}
        self.assertFalse(m.final_source_provider(c, swapped, source, p, p, 0))
        finalizer = copy.deepcopy(use)
        finalizer["residual_query"] = "RETURN key_0 AS pA, key_1 AS pB, 1.0/value_0 AS weight"
        self.assertFalse(m.final_source_provider(c, finalizer, source, p, p, 0))

    def test_virtual_schema_preserves_total_rows_and_inputs(self):
        c, source, use, _ = provider_fixture()
        enum = {"candidates": [c], "uses": [use]}
        before = copy.deepcopy((SCHEMA, STATS))
        schema, stats, jobs, records, failures = m.virtual_prefix_job(
            enum, SCHEMA, STATS, {"producer": {"estimated_materialized_rows": 5}})
        self.assertEqual((SCHEMA, STATS), before)
        self.assertFalse(failures)
        self.assertEqual(len(jobs), 1)
        self.assertIn(use["residual_query"], jobs[0]["cypher"])
        self.assertEqual(stats["vertex_type_statistics"][-1]["count"], 5)
        self.assertEqual(len(schema["schema"]["edge_types"]), 3)
        self.assertEqual(records["whatif:0"]["candidate_id"], "producer")


class PipelineTest(unittest.TestCase):
    def fixture(self):
        producer, source, use, columns = provider_fixture()
        business = {"id": "business", "cypher": "MATCH (p:PERSON) RETURN p",
                    "executions": [{"count": 100}], "computation_source_query_ids": ["source"]}
        consumer, local = candidate("consumer"), candidate("local", kind=0)
        consumer_use = {"source": "business/0/0", "scope": "prefix", "candidate_ids": ["consumer"],
                        "definitions": ["consumer"], "requires_computation_sources": ["source"],
                        "residual_query": "RETURN key_0 AS p"}
        local_use = {"source": "business/0/0", "scope": "local", "candidate_ids": ["local"],
                     "definitions": ["local"], "requires_computation_sources": []}
        enum = {"input": {"queries": [business, source],
                          "history_metadata": {"arrival_summary": {"window_count": 10, "window_seconds": 1}}},
                "candidates": [producer, consumer, local], "uses": [use, consumer_use, local_use],
                "coverage": [{"source": "source/0/0"}], "workload_summary": {"physical_candidate_count": 3}}
        return enum, columns

    def test_pipeline_baseline_remains_unknown_without_dropping_workload_or_ordinary_costs(self):
        import yaml
        enum, columns = self.fixture()
        ordinary = candidate('ordinary')
        enum['candidates'].append(ordinary)
        enum['input']['queries'].append({'id': 'ordinary', 'cypher': 'MATCH(p:PERSON) RETURN p',
                                         'executions': [{'count': 50}]})
        enum['uses'].append({'source': 'ordinary/0/0', 'scope': 'prefix',
                            'candidate_ids': ['ordinary'], 'definitions': ['ordinary'],
                            'requires_computation_sources': [], 'residual_query': 'RETURN key_0 AS p'})

        def fake_probe(probe, job, directory, stem, timeout, reuse):
            out = []
            for q in job["queries"]:
                is_source = "pA" in q["cypher"]
                p = plan(node("PROJECTION", 20 if is_source else 10,
                              node("SCAN_NODE_TABLE", 20 if is_source else 10)),
                         columns if is_source else [("p", GRAPH_TYPE)])
                p["id"] = q["id"]
                out.append(p)
            return {"complete": True, "queries": out}

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            schema, stats = path / "schema.yaml", path / "stats.json"
            schema.write_text(yaml.safe_dump(SCHEMA))
            stats.write_text(json.dumps(STATS))
            with patch.object(m, "run_probe", side_effect=fake_probe):
                scope, profile, report = m.estimate(enum, schema, stats, "unused", path)
            evaluation = evaluate_cost_profile(scope, profile)
            self.assertEqual(evaluation["status"], "needs_cost_data")
            self.assertTrue(any('query_costs.business.baseline' in gap['field'] for gap in evaluation['missing_cost_data']))
            self.assertEqual(report["space_estimated_candidates"], 4)
            self.assertEqual(report["priced_candidates"], 1)
            self.assertEqual(report['retained_estimation_candidates'], 4)
            self.assertEqual(report['supported_storage_candidates'], 4)
            priced_ids = {cid for costs in profile['query_costs'].values()
                          for alternative in costs['alternatives'] for cid in alternative['requires']}
            self.assertEqual(priced_ids, {'ordinary'})
            self.assertEqual(report['complete_alternative_priced_candidates'], len(priced_ids))
            self.assertIn('producer', report['candidate_storage'])
            self.assertIn('producer', {c['id'] for c in scope['candidates']})
            self.assertEqual(report["producer_candidates"], {"source": "producer"})
            self.assertEqual(profile["computation_sources"]["source"]["state"], "candidates")
            self.assertEqual(profile["computation_sources"]["source"]["requires"], ["producer"])
            self.assertIsNone(profile["query_costs"]["business"]["baseline"]["value"])
            self.assertEqual(profile['query_costs']['business']['alternatives'], [])
            self.assertNotIn('business', report['baseline_components'])
            self.assertEqual(report['unpriced_pipeline_queries']['business']['source_ids'], ['source'])
            self.assertTrue(report['unpriced_pipeline_queries']['business']['query_retained_in_workload'])
            self.assertEqual(set(profile['query_costs']), {'business', 'ordinary'})
            self.assertEqual(profile['query_costs']['ordinary']['baseline']['value'], '20')
            self.assertTrue(profile['query_costs']['ordinary']['alternatives'])
            self.assertTrue(all(row['query'] == 'ordinary' for row in report['alternatives']))
            self.assertEqual(scope['workload_summary']['execution_count'], 150)
            self.assertEqual(profile["objective_policy"], "query_only")
            self.assertEqual(profile["cost_unit"], "estimated_row_work")
            self.assertEqual(profile["runtime_validation"], report["runtime_validation"])
            self.assertFalse(report["runtime_validation"]["supports_time_prediction"])
            self.assertIsNone(report["runtime_validation"]["speedup_prediction"])
            self.assertIsNone(report["runtime_validation"]["seconds_per_work_unit"])
            self.assertEqual(report["runtime_validation"]["runtime_guarantee"], "none")
            self.assertEqual(scope['candidates'], enum['candidates'])
            self.assertEqual(scope['uses'], enum['uses'])
            self.assertFalse(scope['estimation_scope']['candidate_filter_applied'])
            self.assertEqual(set(profile['candidate_costs']), {'producer', 'consumer', 'local', 'ordinary'})
            self.assertTrue(all(cost['storage']['value'] is not None for cost in profile['candidate_costs'].values()))
            self.assertEqual({row['id'] for row in report['unpriced_candidates']}, {'producer', 'consumer', 'local'})
            for cid in ('producer', 'consumer', 'local'):
                self.assertFalse(profile['candidate_costs'][cid]['no_read_benefit'])
                self.assertEqual(profile['candidate_costs'][cid]['read_cost_status'], 'unknown_no_complete_alternative')
                self.assertTrue(any(gap['field'] == 'candidate_costs.' + cid + '.read_cost_alternative'
                                    for gap in evaluation['missing_cost_data']))
                self.assertIn('missing_full_physical_request_cost',
                              {row['code'] for row in report['full_pool_coverage']['unknown_read_cost_reasons'][cid]})
            coverage = report['full_pool_coverage']
            self.assertEqual(coverage['candidate_count'], 4)
            self.assertEqual(coverage['usage_count'], len(enum['uses']))
            self.assertEqual(coverage['storage_estimated_count'], 4)
            self.assertEqual(coverage['storage_unknown_count'], 0)
            self.assertEqual(coverage['complete_alternative_priced_ids'], ['ordinary'])
            self.assertEqual(coverage['unknown_read_cost_ids'], ['consumer', 'local', 'producer'])
            self.assertEqual(coverage['unknown_query_baseline_ids'], ['business'])
            self.assertFalse(coverage['full_plan_universe_proved'])
            self.assertEqual(profile['full_pool_coverage'], coverage)
            self.assertEqual(scope['full_pool_coverage'], coverage)
            self.assertIn('Shared parameterized logical-plan estimate', profile['context']['parameter_distribution'])
            self.assertEqual(scope["workload_summary"]["physical_candidate_count"], 4)
            self.assertEqual(scope["original_workload_summary"]["physical_candidate_count"], 3)
            enumeration_path = path / "enumeration.json"
            enumeration_path.write_text(json.dumps(enum))
            stdout, stderr = io.StringIO(), io.StringIO()
            with patch.object(m, "estimate", return_value=(scope, profile, report)), \
                    redirect_stdout(stdout), redirect_stderr(stderr):
                m.main(["--enumeration", str(enumeration_path), "--schema", str(schema),
                        "--statistics", str(stats), "--output-dir", str(path), "--keep-enumeration"])
            self.assertIn("UNCALIBRATED ROW-WORK ONLY", stderr.getvalue())
            self.assertFalse(json.loads(stdout.getvalue())["runtime_validation"]["supports_time_prediction"])

    def test_unknown_cost_reasons_preserve_concrete_joint_refusal_and_search_limits(self):
        from myscripts.index_query_plan_combinations import _atom
        c = candidate('native-only', kind=1)
        c['validation'] = {'semantic_proof': 'rule_checked_under_declared_contracts', 'source_binding': 'passed'}
        use = {'source': 'query/0/0', 'scope': 'local', 'candidate_ids': [c['id']],
               'definitions': [c['definition_key']], 'reads': [{'covered_relationships': [0]}]}
        enumeration = {'input': {'queries': [{'id': 'query'}]}, 'uses': [use], 'candidates': [c]}
        candidates = {c['id']: c}
        refusal = 'Partial label counts currently require native vertex properties'
        prepared = {'queries': {'query': {'unsupported': [{
            'usage_ids': [_atom(use, candidates)['id']], 'reason': refusal}],
            'truncated': True, 'truncation_reasons': ['max_plans']}}}
        before = copy.deepcopy(enumeration)
        result = m.candidate_cost_coverage(enumeration, candidates, {c['id']: {}}, set(),
            {'query': {'baseline': {'value': '100'}}}, prepared, {}, {},
            {c['id']: {'Local rewrite lacks a certified connected region'}}, {}, {})
        self.assertEqual(enumeration, before)
        reasons = result['unknown_read_cost_reasons'][c['id']]
        self.assertIn({'code': 'hypothetical_plan_unsupported', 'reason': refusal, 'query': 'query'}, reasons)
        self.assertIn('local_cost_rule_unsupported', {row['code'] for row in reasons})
        self.assertEqual(result['unknown_reason_candidate_counts']['hypothetical_plan_unsupported'], 1)
        self.assertEqual(result['truncated_plan_queries'], ['query'])
        self.assertFalse(result['full_plan_universe_proved'])
        self.assertEqual(result['unknown_read_cost_ids'], [c['id']])
        self.assertEqual(result['unknown_query_baseline_count'], 0)

    def test_probe_cache_invalidates_on_same_path_statistics_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            schema, stats, probe = directory / "s", directory / "t", directory / "probe"
            schema.write_text("schema")
            stats.write_text(json.dumps({'snapshot': 'first'}))
            probe.write_text("binary")
            job = {"schema": str(schema), "stats_path": str(stats), "queries": []}

            def fake_run(argv, **kwargs):
                Path(argv[2]).write_text(json.dumps({"complete": True, "queries": []}))

            with patch.object(m.subprocess, "run", side_effect=fake_run) as run:
                m.run_probe(probe, job, directory, "cache", reuse=True)
                m.run_probe(probe, job, directory, "cache", reuse=True)
                self.assertEqual(run.call_count, 1)
                stats.write_text(json.dumps({'snapshot': 'second'}))
                m.run_probe(probe, job, directory, "cache", reuse=True)
                self.assertEqual(run.call_count, 2)
                with patch.dict(m.os.environ, {'NEUG_DISABLE_NEIGHBOR_PAIR_COUNT': '1'}):
                    m.run_probe(probe, job, directory, "cache", reuse=True)
                self.assertEqual(run.call_count, 3)


if __name__ == "__main__":
    unittest.main()
