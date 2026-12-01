"""BI19/20 compare original producers, manual FILLs and generated full prefixes."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from myscripts.automatic_index_pipeline import materialized_source_consumer
from myscripts.enumerate_bi_history import instantiate_query
from myscripts.index_candidate_refinements import assign_candidate_ids
from myscripts.index_native_materialization import native_realizations
from myscripts.index_runtime_batches import runner_environment
from myscripts.manual_index_catalog import make_catalog, dependency_closure, TEMPLATE_ROOT
from myscripts.rewrite_index_query import query_stages

ROOT = Path(__file__).resolve().parents[2]
RUNNER = ROOT / "build/tests/unittest/index_rewrite_fixture_runner"
ENGINE = ROOT / "build/examples/cpp/enumerate_bi_history"


def generate(template):
    manifest = json.loads((TEMPLATE_ROOT / "enumeration/manifest-with-provenance.json").read_text())
    spec = manifest["templates"][template]
    source_spec = manifest["computation_sources"][spec["computation_sources"][0]]
    producer = {"id": "original-producer", "role": "computation_source", "parameter_types": {},
                "cypher": (TEMPLATE_ROOT / source_spec["file"]).read_text(),
                "computation_source_spec": source_spec}
    job = json.loads((TEMPLATE_ROOT / "enumeration/coverage-config.json").read_text())
    job["schema"] = str(ROOT / "tests/resources/ldbc/configs/graph-bi.yaml")
    job["limits"].update(prefixes=True, views=1)
    job["carriers"].append({"kind": "edge", "source_labels": ["PERSON"], "destination_labels": ["PERSON"],
                            "relationship_type": "KNOWS", "unique_key": True, "covers_all_keys": False,
                            "preserves_null": True, "preserves_group_presence": True})
    job["queries"] = [producer]
    with tempfile.TemporaryDirectory() as temporary:
        ip, op = Path(temporary) / "input.json", Path(temporary) / "output.json"
        ip.write_text(json.dumps(job))
        result = subprocess.run([str(ENGINE), str(ip), str(op)], capture_output=True,
                                text=True, timeout=60, env=runner_environment())
        if result.returncode:
            raise AssertionError(result.stdout + result.stderr)
        enumeration = assign_candidate_ids(json.loads(op.read_text()))
    native, accesses, builds, _ = native_realizations(enumeration,
        {label: "id" for label in ("PERSON", "COMMENT", "POST", "FORUM", "ORGANISATION")})
    candidates = {c["id"]: c for c in native["candidates"]}
    use = next(u for u in native["uses"] if u.get("scope") == "prefix" and
               u.get("replaced_through_part") == len(query_stages(producer["cypher"])) - 1 and
               len(u["candidate_ids"]) == 1 and
               candidates[u["candidate_ids"][0]]["storage"]["kind"] == "edge" and
               [c["type"] for c in candidates[u["candidate_ids"][0]]["columns"]] == ["DOUBLE"])
    cid, = use["candidate_ids"]
    text, _ = instantiate_query((TEMPLATE_ROOT / spec["file"]).read_text(), spec,
                                {name: None for name in spec["parameter_types"]}, template)
    rendered = materialized_source_consumer(native, {"id": "request", "cypher": text},
                                            {producer["id"]: [use]}, candidates, accesses, [producer["id"]])
    return {"candidate_id": cid, "spec": spec, "baseline_query": text, "automatic_query": rendered["cypher"],
            "automatic_commands": builds[cid]["commands"], "automatic_property": accesses[cid]["value_properties"][0],
            "original_property": source_spec["catalog_projections"][0]["property"],
            "original_update": (TEMPLATE_ROOT / source_spec["provenance"]["file"]).read_text()}


def graph(template):
    commands = ["CREATE NODE TABLE PERSON(id INT64,PRIMARY KEY(id))",
                "CREATE REL TABLE KNOWS(FROM PERSON TO PERSON)",
                "CREATE(:PERSON {id:1}),(:PERSON {id:2}),(:PERSON {id:3}),(:PERSON {id:4})"]
    for a, b in ((1, 2), (2, 3), (1, 3), (3, 4)):
        commands.append(f"MATCH(a:PERSON),(b:PERSON) WHERE a.id={a} AND b.id={b} CREATE(a)-[:KNOWS]->(b)")
    if template == "bi19a":
        commands.extend([
            "CREATE NODE TABLE PLACE(id INT64,PRIMARY KEY(id))",
            "CREATE NODE TABLE COMMENT(id INT64,PRIMARY KEY(id))",
            "CREATE NODE TABLE POST(id INT64,PRIMARY KEY(id))",
            "CREATE REL TABLE HASCREATOR(FROM COMMENT TO PERSON,FROM POST TO PERSON)",
            "CREATE REL TABLE REPLYOF(FROM COMMENT TO COMMENT,FROM COMMENT TO POST)",
            "CREATE REL TABLE ISLOCATEDIN(FROM PERSON TO PLACE)",
            "CREATE(:PLACE {id:10}),(:PLACE {id:20}),(:PLACE {id:30}),(:POST {id:100})",
            "MATCH(m:POST),(p:PERSON) WHERE p.id=2 CREATE(m)-[:HASCREATOR]->(p)",
        ])
        for identifier, author in ((11, 1), (31, 3), (32, 3), (33, 3), (34, 3)):
            commands.extend([
                f"CREATE(:COMMENT {{id:{identifier}}})",
                f"MATCH(m:COMMENT),(p:PERSON) WHERE m.id={identifier} AND p.id={author} CREATE(m)-[:HASCREATOR]->(p)",
                f"MATCH(m:COMMENT),(p:POST) WHERE m.id={identifier} CREATE(m)-[:REPLYOF]->(p)",
            ])
        for person, city in ((1, 10), (3, 20), (4, 30)):
            commands.append(f"MATCH(p:PERSON),(c:PLACE) WHERE p.id={person} AND c.id={city} CREATE(p)-[:ISLOCATEDIN]->(c)")
        return commands, [{"city1Id": 10, "city2Id": 20}, {"city1Id": 20, "city2Id": 10},
                          {"city1Id": 10, "city2Id": 30}], [[1, 2, 39.0], [1, 3, 1e13], [2, 3, 38.0], [3, 4, 1e13]]
    commands.extend([
        "CREATE NODE TABLE ORGANISATION(id INT64,name STRING,PRIMARY KEY(id))",
        "CREATE REL TABLE WORKAT(FROM PERSON TO ORGANISATION)",
        "CREATE REL TABLE STUDYAT(FROM PERSON TO ORGANISATION,classYear INT64)",
        "CREATE(:ORGANISATION {id:100,name:'Company'}),(:ORGANISATION {id:101,name:'University1'}),"
        "(:ORGANISATION {id:102,name:'University2'}),(:ORGANISATION {id:103,name:'University3'})",
    ])
    for person in (1, 2, 4):
        commands.append(f"MATCH(p:PERSON),(o:ORGANISATION) WHERE p.id={person} AND o.id=100 CREATE(p)-[:WORKAT]->(o)")
    for person, university, year in ((1, 101, 2000), (1, 102, 2010), (2, 101, 2007),
                                     (2, 102, 2011), (2, 103, 2014), (3, 103, 2017)):
        commands.append(f"MATCH(p:PERSON),(o:ORGANISATION) WHERE p.id={person} AND o.id={university} CREATE(p)-[:STUDYAT {{classYear:{year}}}]->(o)")
    return commands, [{"company": "Company", "person2Id": 3}, {"company": "Company", "person2Id": 2},
                      {"company": "Company", "person2Id": 4}, {"company": "missing", "person2Id": 3}], \
        [[1, 2, 2.0], [1, 3, 1e13], [2, 3, 4.0], [3, 4, 1e13]]


@unittest.skipUnless(RUNNER.is_file() and ENGINE.is_file(), "Build enumeration and execution fixture runners")
class WeightPipelineThreeWayExecutionTests(unittest.TestCase):
    def compare(self, template):
        generated = generate(template)
        commands, parameters, expected_domain = graph(template)
        catalog = make_catalog()
        units = {c["id"]: c for c in catalog["candidates"]}
        unit_id = "M-knows_" + ("bi19_weight" if template == "bi19a" else "bi20_weight")
        manual_commands = []
        for cid in dependency_closure(catalog, [unit_id]):
            manual_commands.extend(units[cid]["schema_statements"] + [units[cid]["build_statement"]])
        prop = generated["original_property"]
        setups = {"baseline": [f"ALTER TABLE KNOWS ADD {prop} DOUBLE DEFAULT 10000000000000.0", generated["original_update"]],
                  "manual": manual_commands, "automatic": generated["automatic_commands"]}
        results = {}
        # Original and manual BI19/20 use the same field name. Isolated fixtures
        # prevent one arm's FILL from replacing another arm's producer values.
        for arm, setup in setups.items():
            field = generated["automatic_property"] if arm == "automatic" else prop
            queries = [{"id": "domain", "cypher": "MATCH(a:PERSON)-[k:KNOWS]->(b:PERSON) "
                        f"RETURN a.id AS sourceId,b.id AS targetId,k.`{field}` AS weight ORDER BY sourceId,targetId"}]
            for i, values in enumerate(parameters):
                text = generated["automatic_query" if arm == "automatic" else "baseline_query"]
                queries.append({"id": str(i), "cypher": text, "parameters": values,
                                "parameter_types": generated["spec"]["parameter_types"]})
            with tempfile.TemporaryDirectory() as temporary:
                ip, op = Path(temporary) / "input.json", Path(temporary) / "output.json"
                ip.write_text(json.dumps({"commands": commands + setup, "queries": queries}))
                result = subprocess.run([str(RUNNER), str(ip), str(op)], capture_output=True,
                                        text=True, timeout=60, env=runner_environment())
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                actual = {q["id"]: q for q in json.loads(op.read_text())["queries"]}
            self.assertTrue(all(q["ok"] for q in actual.values()), actual)
            results[arm] = actual
        self.assertEqual(results["baseline"]["domain"]["rows"], expected_domain)
        for arm in ("manual", "automatic"):
            for key in results["baseline"]:
                for field in ("rows", "columns", "types"):
                    self.assertEqual(results["baseline"][key][field], results[arm][key][field], (template, arm, key, field))
        return [results["baseline"][str(i)]["rows"] for i in range(len(parameters))]

    def test_bi19_forward_reverse_interactions_sentinel_and_disconnected_cities(self):
        self.assertEqual(self.compare("bi19a"), [[[3, 1, 77.0]], [[1, 3, 77.0]], []])

    def test_bi20_multiple_universities_minimum_sentinel_and_runtime_employer(self):
        self.assertEqual(self.compare("bi20"), [[[2, 4.0], [1, 6.0]], [[1, 2.0]], [], []])


if __name__ == "__main__":
    unittest.main()
