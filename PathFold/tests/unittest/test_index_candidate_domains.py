"""Demand-domain synthesis must preserve orientation, witnesses and zero groups."""
import copy
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from myscripts.index_candidate_domains import RULE, enrich_demand_domains
from myscripts.index_native_materialization import native_realizations
from myscripts.index_runtime_batches import runner_environment


ROOT = Path(__file__).resolve().parents[2]
RUNNER = ROOT / "build/tests/unittest/index_rewrite_fixture_runner"


def fixture():
    def candidate(name, nodes, keys, body):
        return {"id": name, "definition_key": name, "logical_definition_key": name,
                "kind": 1, "keys": keys, "nodes": [{"binding": n, "labels": labels} for n, labels in nodes],
                "columns": [{"kind": 1, "type": "INT64", "structural_key": "rows"}],
                "source_query": body + " RETURN " + ",".join(k + " AS key_" + str(i) for i, k in enumerate(keys)) + ",COUNT(*) AS value_0",
                "storage": {"kind": "derived_edge"},
                "validation": {"semantic_proof": "rule_checked_under_declared_contracts", "source_binding": "passed"}}
    reply = candidate("reply", [("n0", ["PERSON"]), ("n1", ["COMMENT"]),
                                 ("n2", ["COMMENT", "POST"]), ("n3", ["PERSON"])], ["n0", "n3"],
                      "MATCH (n1:COMMENT)-[:CREATOR]->(n0:PERSON),(n1)-[:REPLY]->(n2:COMMENT:POST),(n2)-[:CREATOR]->(n3:PERSON)")
    like = candidate("like", [("n0", ["PERSON"]), ("n1", ["COMMENT", "POST"]), ("n2", ["PERSON"])], ["n0", "n2"],
                     "MATCH (n0:PERSON)-[:LIKES]->(n1:COMMENT:POST),(n1)-[:CREATOR]->(n2:PERSON)")
    relation = {"binding": "_k", "source": 0, "destination": 1, "types": ["KNOWS"],
                "directed": False, "recursive": False, "lower_bound": 1, "upper_bound": 1}
    nodes = [{"binding": "_a", "labels": ["PERSON"]}, {"binding": "_b", "labels": ["PERSON"]}]
    parts = {"q/0/0": {"nodes": nodes, "relationships": [relation], "input_bindings": [],
                       "clauses": [{"relationships": [0], "optional": False}]},
             "q/0/1": {"nodes": [], "relationships": [], "input_bindings": ["_a", "_b", "_k"], "clauses": []},
             "q/0/2": {"nodes": nodes, "relationships": [], "input_bindings": ["_a", "_b", "_k"], "clauses": []}}
    uses = []
    for c, part, mapping in ((reply, "q/0/0", {"_a": "n0", "_b": "n3", "_reply": "n1", "_target": "n2"}),
                             (like, "q/0/2", {"_a": "n0", "_b": "n2", "_message": "n1"})):
        uses.append({"source": part, "query_part_ref": part, "candidate_ids": [c["id"]],
                     "definitions": [c["definition_key"]],
                     "reads": [{"bindings": mapping, "covered_relationships": [1, 2, 3], "optional": True}]})
    return {"input": {"carriers": [{"kind": "edge", "relationship_type": "KNOWS", "source_labels": ["PERSON"],
                                   "destination_labels": ["PERSON"], "unique_key": True,
                                   "preserves_group_presence": True, "preserves_null": True}],
                      "constraints": {"relationships": [{"types": ["KNOWS"], "unique_endpoints": True}]},
                      "limits": {"columns": 4}, "queries": []},
            "query_parts": parts, "uses": uses, "candidates": [reply, like]}


def generated(enumeration):
    return [c for c in enumeration["candidates"] if c.get("derivation", {}).get("rule") == RULE]


def read_fixture():
    """A complete local R2b proof for a raw count (not a Boolean score)."""
    data = fixture()
    def variable(binding, nullable=False):
        return {"kind": 1, "binding": binding, "name": "", "cypher": "`" + binding + "`",
                "type": "NODE", "nullable": nullable, "children": []}
    aggregate = {"kind": 5, "binding": "", "name": "COUNT", "cypher": "COUNT(`_reply`)",
                 "type": "INT64", "nullable": False, "children": [variable("_reply", True)]}
    groups = [variable(n) for n in ("_a", "_b", "_k")]
    part = data["query_parts"]["q/0/0"]
    part["nodes"] += [{"binding": "_reply", "labels": ["COMMENT"]}, {"binding": "_target", "labels": ["COMMENT", "POST"]}]
    for binding, source, destination, types in (("_creator1", 2, 0, ["CREATOR"]),
                                               ("_replyedge", 2, 3, ["REPLY"]),
                                               ("_creator2", 3, 1, ["CREATOR"])):
        part["relationships"].append({"binding": binding, "source": source, "destination": destination,
                                      "types": types, "directed": True, "recursive": False,
                                      "lower_bound": 1, "upper_bound": 1, "match_group": 1})
    part["relationships"][0]["match_group"] = 0
    part["clauses"] = [{"position": 0, "nodes": [0, 1], "relationships": [0], "optional": False,
                        "predicates": [], "bound_before": [], "introduced": ["_a", "_b", "_k"]},
                       {"position": 1, "nodes": [0, 1, 2, 3], "relationships": [1, 2, 3], "optional": True,
                        "predicates": [], "bound_before": ["_a", "_b", "_k"],
                        "introduced": ["_reply", "_target", "_creator1", "_replyedge", "_creator2"]}]
    part.update(aggregates=[aggregate], group_by=groups, outputs=groups + [aggregate], predicates=[])
    use = data["uses"][0]
    use.update(scope="local", aliases={"_a": "a", "_b": "b", "_k": "k", "_reply": "c", "_target": "t"},
               distinct=False, outputs=groups + [aggregate], group_by=groups,
               remaining_relationships=[0], remaining_filters=[], post_expressions=[],
               recoveries=[{"aggregate": aggregate, "rule": "R2b", "reads": [0], "required_columns": ["rows"],
                            "no_match_operand": {"kind": 0, "name": "NULL", "binding": "", "children": [],
                                                 "cypher": "NULL", "type": "NODE", "nullable": True}}])
    use["reads"][0].update(clause=1, columns={"rows": 0}, carriers=[0], match_predicates=[],
                           null_bindings=part["clauses"][-1]["introduced"], no_match_projections={})
    use["reads"][0]["bindings"].update(_creator1="e0", _replyedge="e1", _creator2="e2")
    sql = ("MATCH(a:PERSON)-[k:KNOWS]-(b:PERSON) "
           "OPTIONAL MATCH(a)<-[:CREATOR]-(c:COMMENT)-[:REPLY]->(t:COMMENT:POST)-[:CREATOR]->(b) "
           "WITH a,b,k,count(c) AS total RETURN a.id AS source,b.id AS target,total ORDER BY source,target,total")
    data["input"]["queries"] = [{"id": "q", "cypher": sql}]
    return data


class DemandDomainTests(unittest.TestCase):
    def test_definitions_are_parameter_free_stable_and_do_not_fabricate_reads(self):
        source = fixture()
        original = copy.deepcopy(source)
        out = enrich_demand_domains(source)
        self.assertEqual(source, original)
        self.assertEqual(out["uses"], source["uses"])
        self.assertEqual(len(generated(out)), 8)
        self.assertEqual(len(out["domain_read_obligations"]), 4)
        for c in generated(out):
            self.assertEqual(c["id"], "I-" + hashlib.sha256(c["definition_key"].encode()).hexdigest()[:16])
            self.assertNotIn("$", c["source_query"])
            self.assertEqual(c["source_query"].count(":`KNOWS`"), 1)
            self.assertEqual(c["validation"]["source_binding"], "pending")
            self.assertTrue(any(a["expression"] == "SUM(1)" and a["column"] == 0 for a in c["aggregate_aliases"]))
        source["candidates"].reverse()
        source["uses"].reverse()
        self.assertEqual(generated(enrich_demand_domains(source)), generated(out))
        self.assertEqual(enrich_demand_domains(out)["candidates"], out["candidates"])

    def test_demand_must_be_mandatory_unique_and_survive_scope(self):
        for mutation in ("no_demand", "optional_demand", "not_unique", "no_carrier"):
            with self.subTest(mutation=mutation):
                source = fixture()
                if mutation == "no_demand":
                    source["query_parts"]["q/0/0"]["relationships"] = []
                elif mutation == "optional_demand":
                    source["query_parts"]["q/0/0"]["clauses"][0]["optional"] = True
                elif mutation == "not_unique":
                    source["input"]["constraints"]["relationships"][0]["unique_endpoints"] = False
                else:
                    source["input"]["carriers"] = []
                self.assertFalse(generated(enrich_demand_domains(source)))
        source = fixture()
        source["query_parts"]["q/0/1"]["input_bindings"].remove("_k")
        self.assertEqual({tuple(c["derivation"]["base_candidate_ids"]) for c in generated(enrich_demand_domains(source))}, {("reply",)})

    def test_unsafe_sources_and_runtime_parameters_are_not_generalized(self):
        for replacement in ("COUNT(DISTINCT n1)", "SUM(n1.id)"):
            source = fixture()
            for c in source["candidates"]:
                c["source_query"] = c["source_query"].replace("COUNT(*)", replacement)
            self.assertFalse(generated(enrich_demand_domains(source)))
        source = fixture()
        for c in source["candidates"]:
            c["source_query"] = c["source_query"].replace(" RETURN ", " WHERE n0.id=$id RETURN ")
        self.assertFalse(generated(enrich_demand_domains(source)))
        source = fixture()
        for c in source["candidates"]:
            c["source_query"] = c["source_query"].replace("MATCH ", "OPTIONAL MATCH ", 1)
        self.assertFalse(generated(enrich_demand_domains(source)))
        source = fixture()
        for c in source["candidates"]:
            c["source_query"] = c["source_query"].replace(":CREATOR", ":KNOWS")
        self.assertFalse(generated(enrich_demand_domains(source)))

    def test_count_and_sum_one_fuse_and_columns_obey_the_budget(self):
        source = fixture()
        alias = copy.deepcopy(source["candidates"][0])
        alias.update(id="reply-sum", definition_key="reply-sum")
        alias["source_query"] = alias["source_query"].replace("COUNT(*)", "SUM(1)")
        source["candidates"].append(alias)
        use = copy.deepcopy(source["uses"][0])
        use.update(candidate_ids=["reply-sum"], definitions=["reply-sum"])
        source["uses"].append(use)
        out = enrich_demand_domains(source)
        self.assertEqual(len(generated(out)), 8)
        reply = [c for c in generated(out) if "reply" in c["derivation"]["base_candidate_ids"]]
        self.assertTrue(all(c["derivation"]["base_candidate_ids"] == ["reply", "reply-sum"] for c in reply))
        self.assertTrue(all(c["derivation"]["statistics"][1]["label"] == "POST" for c in reply if len(c["columns"]) == 2))
        for candidate in reply:
            if len(candidate["columns"]) == 2:
                column = candidate["columns"][1]
                self.assertEqual(column["kind"], 3)
                self.assertEqual(column["expression"]["name"], "CASE")
                self.assertEqual(column["expression"]["type"], "INT64")
                self.assertIn("label(`n2`) = 'POST'", column["expression"]["cypher"])
        source["input"]["limits"]["columns"] = 1
        self.assertEqual(len(generated(enrich_demand_domains(source))), 4)


@unittest.skipUnless(RUNNER.is_file(), "Build index_rewrite_fixture_runner")
class DemandDomainExecutionTests(unittest.TestCase):
    def test_generated_complete_reads_keep_fallback_reciprocal_edges_and_self_loops(self):
        from myscripts.index_candidate_domain_reads import enrich_domain_reads
        from myscripts.rewrite_index_query import render_query
        original = read_fixture()
        expanded = enrich_domain_reads(enrich_demand_domains(original))
        selected = [copy.deepcopy(c) for c in generated(expanded) if "reply" in c["derivation"]["base_candidate_ids"]]
        # The fixture executes the source FILL before any generated query;
        # production promotion to passed belongs to the validation pipeline.
        for c in selected:
            c["validation"]["source_binding"] = "passed"
        ids = {c["id"] for c in selected}
        uses = [u for u in expanded["uses"] if u.get("demand_domain_read") and set(u["candidate_ids"]) <= ids]
        self.assertEqual(len(uses), 6)  # count / count+POST, each fwd / rev / both
        native, accesses, builds, rejected = native_realizations({"candidates": selected, "uses": uses}, {"PERSON": "id"})
        self.assertFalse(rejected)
        source = original["input"]["queries"][0]["cypher"]
        queries = [{"id": "baseline", "cypher": source}]
        for index, use in enumerate(native["uses"]):
            rendered = render_query(source, [use], accesses, {c["id"]: c for c in native["candidates"]})
            self.assertEqual(rendered["status"], "rewritten", rendered)
            queries.append({"id": "plan-" + str(index), "cypher": rendered["cypher"]})
        commands = ["CREATE NODE TABLE PERSON(id INT64,PRIMARY KEY(id))",
                    "CREATE NODE TABLE POST(id INT64,PRIMARY KEY(id))", "CREATE NODE TABLE COMMENT(id INT64,PRIMARY KEY(id))",
                    "CREATE REL TABLE KNOWS(FROM PERSON TO PERSON)",
                    "CREATE REL TABLE CREATOR(FROM POST TO PERSON,FROM COMMENT TO PERSON)",
                    "CREATE REL TABLE REPLY(FROM COMMENT TO POST,FROM COMMENT TO COMMENT)",
                    "CREATE (:PERSON {id:1}),(:PERSON {id:2}),(:PERSON {id:3}),(:PERSON {id:4})",
                    "CREATE (:POST {id:101}),(:POST {id:201}),(:COMMENT {id:11}),(:COMMENT {id:12}),(:COMMENT {id:21}),(:COMMENT {id:41})"]
        for a, b in ((1, 1), (1, 2), (2, 1), (2, 3)):
            commands.append(f"MATCH(a:PERSON),(b:PERSON) WHERE a.id={a} AND b.id={b} CREATE(a)-[:KNOWS]->(b)")
        for label, message, owner in (("POST", 101, 1), ("POST", 201, 2), ("COMMENT", 11, 1),
                                      ("COMMENT", 12, 1), ("COMMENT", 21, 2), ("COMMENT", 41, 4)):
            commands.append(f"MATCH(m:{label}),(p:PERSON) WHERE m.id={message} AND p.id={owner} CREATE(m)-[:CREATOR]->(p)")
        for comment, post in ((11, 201), (12, 101), (21, 101), (41, 201)):
            commands.append(f"MATCH(c:COMMENT),(p:POST) WHERE c.id={comment} AND p.id={post} CREATE(c)-[:REPLY]->(p)")
        for build in builds.values():
            commands += build["commands"]
        with tempfile.TemporaryDirectory() as directory:
            ip, op = Path(directory) / "input.json", Path(directory) / "output.json"
            ip.write_text(json.dumps({"commands": commands, "queries": queries}))
            run = subprocess.run([str(RUNNER), str(ip), str(op)], capture_output=True, text=True,
                                 timeout=60, env=runner_environment())
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            data = json.loads(op.read_text())["queries"]
        self.assertTrue(all(q["ok"] for q in data), data)
        baseline = data[0]["rows"]
        self.assertTrue(any(row[:2] == [1, 1] and row[2] > 0 for row in baseline))
        self.assertTrue(any(row[:2] == [2, 3] and row[2] == 0 for row in baseline))
        self.assertFalse(any(row[0] == 4 or row[1] == 4 for row in baseline))
        for query in data[1:]:
            self.assertEqual(query["rows"], baseline, query["id"])

    def test_fill_and_both_direction_reads_preserve_typed_counts_and_zero_groups(self):
        enumeration = enrich_demand_domains(fixture())
        selected = [c for c in generated(enumeration)
                    if ("reply" in c["derivation"]["base_candidate_ids"] and len(c["columns"]) == 2)
                    or ("like" in c["derivation"]["base_candidate_ids"] and len(c["columns"]) == 1)]
        native, accesses, builds, rejected = native_realizations({"candidates": selected, "uses": []}, {"PERSON": "id"})
        self.assertFalse(rejected)
        commands = ["CREATE NODE TABLE PERSON(id INT64,PRIMARY KEY(id))",
                    "CREATE NODE TABLE POST(id INT64,PRIMARY KEY(id))", "CREATE NODE TABLE COMMENT(id INT64,PRIMARY KEY(id))",
                    "CREATE REL TABLE KNOWS(FROM PERSON TO PERSON)",
                    "CREATE REL TABLE CREATOR(FROM POST TO PERSON,FROM COMMENT TO PERSON)",
                    "CREATE REL TABLE REPLY(FROM COMMENT TO POST,FROM COMMENT TO COMMENT)",
                    "CREATE REL TABLE LIKES(FROM PERSON TO POST,FROM PERSON TO COMMENT)",
                    "CREATE (:PERSON {id:1}),(:PERSON {id:2}),(:PERSON {id:3}),(:PERSON {id:4})",
                    "CREATE (:POST {id:20}),(:COMMENT {id:20}),(:COMMENT {id:11}),(:COMMENT {id:12}),(:COMMENT {id:21}),(:COMMENT {id:31})"]
        for a, b in ((1, 2), (2, 1), (2, 4)):
            commands.append(f"MATCH(a:PERSON),(b:PERSON) WHERE a.id={a} AND b.id={b} CREATE(a)-[:KNOWS]->(b)")
        for label, message, person in (("POST", 20, 2), ("COMMENT", 20, 2), ("COMMENT", 11, 1),
                                        ("COMMENT", 12, 1), ("COMMENT", 21, 2), ("COMMENT", 31, 3)):
            commands.append(f"MATCH(m:{label}),(p:PERSON) WHERE m.id={message} AND p.id={person} CREATE(m)-[:CREATOR]->(p)")
        for comment, target_label, target in ((11, "POST", 20), (12, "COMMENT", 20), (21, "COMMENT", 11), (31, "POST", 20)):
            commands.append(f"MATCH(c:COMMENT),(m:{target_label}) WHERE c.id={comment} AND m.id={target} CREATE(c)-[:REPLY]->(m)")
        for person, label, message in ((1, "POST", 20), (1, "COMMENT", 20), (2, "COMMENT", 11), (3, "POST", 20)):
            commands.append(f"MATCH(p:PERSON),(m:{label}) WHERE p.id={person} AND m.id={message} CREATE(p)-[:LIKES]->(m)")
        for build in builds.values():
            commands += build["commands"]
        queries = []
        by_source = {"reply": {}, "like": {}}
        for c in selected:
            owner = c["derivation"]["base_candidate_ids"][0]
            original = next(x for x in fixture()["candidates"] if x["id"] == owner)
            direction = "forward" if c["keys"] == original["keys"] else "reverse"
            by_source[owner][direction] = accesses[c["id"] + "-native"]
            access = accesses[c["id"] + "-native"]
            from myscripts.index_native_presence import presence_condition
            values = ["CASE WHEN " + presence_condition(access, 'k') + " THEN k.`" + prop + "` ELSE 0 END"
                      for prop in access["value_properties"]]
            queries.append({"id": owner + "-" + direction,
                            "cypher": "MATCH(a:PERSON)-[k:KNOWS]->(b:PERSON) RETURN a.id,b.id," + ",".join(values) + " ORDER BY a.id,b.id"})
        # The explicit example deliberately retains the undirected carrier.
        # Each physical KNOWS edge chooses the correct statistics orientation.
        for owner in ("reply", "like"):
            expressions = []
            for column in range(2 if owner == "reply" else 1):
                terms = []
                for direction in ("forward", "reverse"):
                    a = by_source[owner][direction]
                    terms.append("CASE WHEN " + presence_condition(a, 'k') + " THEN k.`" + a["value_properties"][column] + "` ELSE 0 END")
                expressions.append("CASE WHEN START_NODE(k)=a THEN " + terms[0] + " ELSE " + terms[1] + " END")
            queries.append({"id": owner + "-undirected", "cypher":
                            "MATCH(a:PERSON)-[k:KNOWS]-(b:PERSON) RETURN a.id,b.id," + ",".join(expressions) + " ORDER BY a.id,b.id"})
        queries.append({"id": "noncarrier", "cypher": "MATCH(a:PERSON)-[k:KNOWS]->(b:PERSON) WHERE a.id=3 RETURN a.id,b.id"})
        with tempfile.TemporaryDirectory() as directory:
            ip, op = Path(directory) / "input.json", Path(directory) / "output.json"
            ip.write_text(json.dumps({"commands": commands, "queries": queries}))
            run = subprocess.run([str(RUNNER), str(ip), str(op)], capture_output=True, text=True,
                                 timeout=60, env=runner_environment())
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            data = json.loads(op.read_text())["queries"]
        self.assertTrue(all(q["ok"] for q in data), data)
        rows = {q["id"]: q["rows"] for q in data}
        self.assertEqual(rows["reply-forward"], [[1, 2, 2, 1], [2, 1, 1, 0], [2, 4, 0, 0]])
        self.assertEqual(rows["reply-reverse"], [[1, 2, 1, 0], [2, 1, 2, 1], [2, 4, 0, 0]])
        self.assertEqual(rows["like-forward"], [[1, 2, 2], [2, 1, 1], [2, 4, 0]])
        self.assertEqual(rows["like-reverse"], [[1, 2, 1], [2, 1, 2], [2, 4, 0]])
        self.assertEqual(rows["reply-undirected"], [[1, 2, 2, 1], [1, 2, 2, 1], [2, 1, 1, 0], [2, 1, 1, 0], [2, 4, 0, 0], [4, 2, 0, 0]])
        self.assertEqual(rows["like-undirected"], [[1, 2, 2], [1, 2, 2], [2, 1, 1], [2, 1, 1], [2, 4, 0], [4, 2, 0]])
        self.assertEqual(rows["noncarrier"], [])


if __name__ == "__main__":
    unittest.main()
