"""The human baseline must obey the same parameter and storage contracts."""
import copy
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from myscripts import manual_index_catalog as manual
from myscripts.enumerate_bi_history import instantiate_query
from myscripts.index_runtime_batches import runner_environment


def shared_workload(owners=None):
    manifest = json.loads((manual.TEMPLATE_ROOT / "enumeration/manifest-with-provenance.json").read_text())
    queries = []
    for owner, spec in manifest["templates"].items():
        if owners is not None and owner not in owners:
            continue
        values = {name: None for name in spec.get("parameter_types", {})}
        values.update({name: 3 for name in spec.get("structural_parameters", [])})
        source = (manual.TEMPLATE_ROOT / spec["file"]).read_text()
        sql, _ = instantiate_query(source, spec, values, owner)
        queries.append({"id": owner + "-shared", "cypher": sql, "templates": [owner],
                        "parameter_mode": "shared", "parameter_types": spec.get("parameter_types", {})})
    # These fixtures construct at most one location per person and one parent
    # per place. Native scalar projection must receive the same explicit
    # source declarations as a real campaign; the manual catalog invents none.
    return {"input": {"queries": queries, "constraints": {"relationships": [
        {"types": ["ISLOCATEDIN"], "at_most_one_outgoing": True},
        {"types": ["ISPARTOF"], "at_most_one_outgoing": True}]}},
        "candidates": [], "uses": []}


class ManualCatalogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalog = manual.make_catalog()

    def test_parameter_detection_separates_constants_comments_and_property_maps(self):
        self.assertEqual(manual.runtime_markers("MATCH (p {name:'China'})-[:R*3..5]->() RETURN p"), [])
        self.assertEqual(manual.runtime_markers("RETURN '$literal' /* $hidden {} */"), [])
        self.assertEqual(manual.runtime_markers("MATCH (p {id:$personId}) RETURN p"), ["$personId"])
        self.assertEqual(manual.runtime_markers("RETURN TIMESTAMP('{}'), {}"), ["legacy:{}"])
        self.assertEqual(manual.runtime_markers("RETURN $`odd name`"), ["$`odd name`"])

    def test_statement_parser_preserves_literals_and_relationships(self):
        value = "FILL /* annotation ; */ T(x) FROM (MATCH (a)--(b) RETURN 'a;b', a.id); // next ;\nRETURN 'x';"
        parsed = manual.statements(value)
        self.assertEqual(len(parsed), 2)
        self.assertIn("(a)--(b)", parsed[0])
        self.assertIn("'a;b'", parsed[0])
        self.assertEqual(manual.fill_target(parsed[0]), ("T", ("x",)))

    def test_parameter_dependent_builds_are_excluded_without_specialization(self):
        self.assertEqual({x["template_id"] for x in self.catalog["excluded_runtime_dependent"]},
                         {"bi2", "bi7", "bi8", "bi12", "bi16", "bi18"})
        for candidate in self.catalog["candidates"]:
            self.assertEqual(manual.runtime_markers(candidate["build_statement"]), [])
            self.assertIsNone(candidate["storage_bytes"])
            self.assertEqual(candidate["storage_status"], "unmeasured")

    def test_build_deduplicates_shared_properties_and_orders_dependencies(self):
        script = manual.build_script(self.catalog, ["M-knows_bi15_weight", "M-knows_bi19_weight"])
        commands = manual.statements(script)
        targets = [manual.fill_target(s) for s in commands if manual.fill_target(s)]
        self.assertEqual(len(targets), 4)
        self.assertEqual(len(set(targets)), len(targets))
        self.assertEqual(targets[-1], ("KNOWS", ("weight_bi19",)))
        self.assertEqual(targets[0], ("KNOWS", ("bi15_weight",)))
        self.assertEqual(targets[1], ("KNOWS", ("bi14_case1_fwd", "bi15_post_fwd", "bi14_case2_rev")))
        self.assertEqual(sum(manual.schema_target(s) == "KNOWS.bi14_case1_fwd" for s in commands), 1)
        self.assertFalse(any("DROP" in s.split() for s in commands))

    def test_corrected_bi15_weight_preserves_producer_eligibility_and_provenance(self):
        units = {unit["id"]: unit for unit in self.catalog["candidates"]}
        weight = units["M-knows_bi15_weight"]
        self.assertEqual(weight["build_dependencies"], [])
        self.assertEqual(manual.dependency_closure(self.catalog, [weight["id"]]), [weight["id"]])
        self.assertIn("OPTIONAL MATCH", weight["build_statement"])
        self.assertIn("[:REPLYOF*0..]", weight["build_statement"])
        self.assertIn("[:CONTAINEROF]", weight["build_statement"])
        self.assertIn("CASE forum IS NOT NULL", weight["build_statement"])
        correction, = weight["semantic_corrections"]
        source = (manual.TEMPLATE_ROOT / correction["source_file"]).read_text()
        self.assertEqual(correction["source_sha256"], manual.hashlib.sha256(source.encode()).hexdigest())
        self.assertIn("knows.bi14_case1_fwd", correction["original_build_statement"])
        self.assertEqual(correction["original_build_dependencies"],
                         ["M-knows_reply_fwd", "M-knows_reply_rev"])
        self.assertNotEqual(correction["original_definition_sha256"], weight["definition_sha256"])
        self.assertTrue(any(origin.get("role", "").startswith("corrected_producer")
                            for origin in weight["origins"]))
        for key in ("M-knows_reply_fwd", "M-knows_reply_rev"):
            self.assertFalse(units[key]["semantic_corrections"])
            self.assertNotIn("CONTAINEROF", units[key]["build_statement"])

    def test_country_presence_requires_verified_physical_protocol(self):
        unit = next(c for c in self.catalog["candidates"] if c["name"] == "person_country")
        self.assertEqual(manual.validated_presence_property(unit), "countryName_present")
        self.assertEqual(unit["properties"], ["countryName", "countryName_present"])
        logical = manual.row_candidate(unit)
        self.assertEqual(logical["columns"], [{"binding": "value_0", "type": "STRING"}])
        self.assertNotIn("true", logical["source_query"].lower())
        self.assertIn("country.name AS value_0", logical["source_query"])
        for change in ("source", "default", "position"):
            with self.subTest(change=change):
                bad = copy.deepcopy(unit)
                if change == "source":
                    bad["build_statement"] = bad["build_statement"].replace(", true)", ", false)")
                elif change == "default":
                    bad["schema_statements"][-1] = bad["schema_statements"][-1].replace("DEFAULT false", "DEFAULT true")
                else:
                    bad["presence"]["projection_index"] = 1
                with self.assertRaisesRegex(ValueError, "presence protocol"):
                    manual.row_candidate(bad)

    def test_native_country_requires_explicit_functional_input(self):
        base = shared_workload({'bi11'})
        _, prepared = manual.make_native_workload(base, self.catalog)
        source = prepared['native_builds']['M-person_country-native']['commands'][-1]
        self.assertIn('NEUG_ASSUME_FUNCTIONAL_V1', source)
        self.assertIn('manualLocation', source)
        self.assertIn('manualCountry', source)
        for relationships in ([], [{'types': ['ISLOCATEDIN'], 'at_most_one_outgoing': True}],
                              [{'types': ['ISLOCATEDIN', 'ISPARTOF'], 'at_most_one_incoming': True}]):
            missing = copy.deepcopy(base)
            missing['input']['constraints'] = {'relationships': relationships}
            with self.subTest(relationships=relationships):
                with self.assertRaisesRegex(ValueError, 'explicit source functional constraints'):
                    manual.make_native_workload(missing, self.catalog)

    def test_native_node_counts_share_proved_positive_presence_protocol(self):
        _, prepared = manual.make_native_workload(shared_workload({'bi5', 'bi6'}), self.catalog)
        for name in ('comment_like_count', 'comment_reply_count', 'post_like_count',
                     'post_reply_count', 'person_like_count'):
            branches = prepared['native_builds']['M-' + name + '-native']['branches']
            for branch in branches:
                with self.subTest(name=name):
                    self.assertIsNone(branch['presence_column'])
                    self.assertEqual(branch['presence_count_column'], branch['value_columns'][0])
                    self.assertEqual(branch['presence_proof']['rule'], 'positive_count_identifies_group_v1')
                    self.assertNotIn(', true', branch['fill'])
                    self.assertTrue(any('DEFAULT 0' in ddl for ddl in branch['ddl']))
        for query in prepared['jobs']:
            self.assertIn('<> 0', query['cypher'])
            self.assertNotIn('`None`', query['cypher'])

    def test_unknown_and_cyclic_dependency_rejected(self):
        with self.assertRaisesRegex(ValueError, "Unknown"):
            manual.dependency_closure(self.catalog, ["missing"])
        catalog = copy.deepcopy(self.catalog)
        catalog["candidates"][0]["build_dependencies"] = [catalog["candidates"][0]["id"]]
        with self.assertRaisesRegex(ValueError, "cycle"):
            manual.dependency_closure(catalog, [catalog["candidates"][0]["id"]])

    def test_manual_aggregate_defaults_are_zero_and_all_units_have_provenance(self):
        for c in self.catalog["candidates"]:
            self.assertTrue(c["origins"], c["id"])
            if c["name"] in {"comment_like_count", "comment_reply_count", "post_like_count", "post_reply_count", "person_like_count"}:
                self.assertIn("DEFAULT 0", c["schema_statements"][0])
        self.assertEqual(len(self.catalog["candidates"]), 17)

    def test_bi11_source_is_authoritative_and_identical_rewrites_are_not_certified(self):
        queries = {q["template_id"]: q for q in self.catalog["queries"]}
        self.assertEqual(queries["bi11"]["baseline_file"], "bi11/query.cypher")
        for name in ("bi9", "bi10", "bi11", "bi13", "bi14a"):
            entry = next(q for q in queries[name]["query_files"] if q["file"].endswith("pathfold.cypher"))
            self.assertTrue(entry["text_identical_to_baseline"])
            self.assertEqual(queries[name]["comparison_status"], "pending_actual_validation")

    def test_row_backend_definitions_never_specialize_parameters_and_use_real_physical_ids(self):
        enumeration, prepared = manual.make_row_workload(shared_workload(), self.catalog)
        self.assertEqual(len(enumeration["candidates"]), 14)
        self.assertEqual(len(prepared["pending_plans"]), 29)
        candidates = {c["id"] for c in enumeration["candidates"]}
        for c in enumeration["candidates"]:
            self.assertEqual(manual.runtime_markers(c["source_query"]), [])
            self.assertNotIn("[:ROOT_POST]", c["source_query"])
        jobs = {q["id"]: q for q in prepared["jobs"]}
        for plan in prepared["pending_plans"]:
            self.assertTrue(all(cid.removesuffix("-rows") in candidates for cid in plan["requires"]))
            self.assertTrue(manual.runtime_markers(jobs[plan["id"]]["cypher"]))
            self.assertIn("requires_complete_query_execution", plan["semantic_check"])
        bi11 = next(q for q in jobs.values() if ":bi11-" in q["id"])["cypher"]
        self.assertEqual(bi11.count("$startDate"), 3)
        self.assertEqual(bi11.count("$endDate"), 3)
        self.assertNotIn("ISLOCATEDIN", bi11)
        from myscripts.evaluate_index_candidates import inventory
        from myscripts.measure_index_runtime import row_realizations
        for q in enumeration["input"]["queries"]:
            q["executions"] = [{"count": 1}]
        physical, _ = row_realizations(enumeration)
        related = inventory(physical)[4]
        for plan in prepared["pending_plans"]:
            self.assertTrue(all(plan["query_id"] in related[cid] for cid in plan["requires"]))
        bi11_plan = next(p for p in prepared["pending_plans"] if p["query_id"].startswith("bi11-"))
        self.assertEqual(bi11_plan["read_use_count"], 3)

    def test_budget_plans_include_every_bi5_and_bi14_stage_subset(self):
        from myscripts.rewrite_index_query import query_stages
        for backend in ("rows", "native"):
            base = shared_workload({"bi5", "bi14a"})
            _, prepared = manual.make_row_workload(base, self.catalog, backend=backend)
            jobs = {q["id"]: q for q in prepared["jobs"]}
            self.assertEqual(len(jobs), len(prepared["pending_plans"]))
            for owner, positions in (("bi5", (0, 1)), ("bi14a", (0, 2, 4, 6))):
                original = next(q["cypher"] for q in base["input"]["queries"] if q["templates"] == [owner])
                stages = query_stages(original)
                plans = [p for p in prepared["pending_plans"]
                         if p["query_id"] == owner + "-shared" and "replaced_aggregate_stages" in p["evidence"]]
                expected = {tuple(p for bit, p in enumerate(positions) if mask & (1 << bit))
                            for mask in range(1, 1 << len(positions))}
                self.assertEqual({tuple(p["evidence"]["replaced_aggregate_stages"]) for p in plans}, expected)
                for plan in plans:
                    selected = plan["evidence"]["replaced_aggregate_stages"]
                    sql = jobs[plan["id"]]["cypher"]
                    self.assertEqual(plan["requires"], list(dict.fromkeys(plan["requires"])))
                    self.assertEqual(plan["read_use_count"], 2 * len(selected))
                    self.assertEqual(sql[sql.index("RETURN"):], original[original.index("RETURN"):])
                    # All unmatched aggregation stages retain their online
                    # OPTIONAL, grouping and projection expressions verbatim.
                    for position in set(positions) - set(selected):
                        stage = stages[position]
                        online = original[stage["begin"]:stage["tail"]].strip()
                        self.assertIn(online, sql)
                    # The selected stage retains the original grouping keys;
                    # a per-row lookup must be summed at that same boundary.
                    for position in selected:
                        for item in stages[position]["items"]:
                            if not item["expression"].lower().startswith("count("):
                                self.assertIn(item["expression"], sql)
            bi14 = {tuple(p["evidence"]["replaced_aggregate_stages"]): p
                    for p in prepared["pending_plans"] if p["query_id"] == "bi14a-shared"
                    and "replaced_aggregate_stages" in p["evidence"]}
            self.assertEqual(len(bi14[(0, 2)]["requires"]), 2)
            self.assertEqual(len(bi14[(4, 6)]["requires"]), 2)
            self.assertEqual(len(bi14[(0, 2, 4, 6)]["requires"]), 4)
            self.assertEqual(bi14[(0, 2, 4, 6)]["read_use_count"], 8)
            self.assertTrue(any(p["id"].endswith(":knows-interactions") and p["read_use_count"] == 4
                                for p in prepared["pending_plans"]))


RUNNER = manual.ROOT / "build/tests/unittest/index_rewrite_fixture_runner"


@unittest.skipUnless(RUNNER.is_file(), "Build index_rewrite_fixture_runner for manual semantic checks")
class ManualRowExecutionTests(unittest.TestCase):
    def compare_fixture(self, owner, commands, parameter_values, backend="rows"):
        from myscripts.measure_index_runtime import row_realizations, materialization_commands
        base = shared_workload({owner})
        enum, prepared = manual.make_row_workload(base, backend=backend)
        if backend == "native":
            from myscripts.index_native_materialization import native_realizations
            keys = {label: ("id", "INT64") for c in enum["candidates"] for n in c["nodes"] for label in n["labels"]}
            physical, _, native_builds, rejected = native_realizations(enum, keys)
            self.assertFalse(rejected)
        else:
            physical, _ = row_realizations(enum)
        needed = {cid for p in prepared["pending_plans"] for cid in p["explicit_views"]}
        candidates = [c for c in physical["candidates"] if c["id"] in needed]
        original = base["input"]["queries"][0]
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)

            def invoke(name, setup, queries):
                ip, op = folder / (name + ".json"), folder / (name + "-out.json")
                ip.write_text(json.dumps({"commands": setup, "queries": queries}))
                result = subprocess.run([str(RUNNER), str(ip), str(op)], capture_output=True, text=True,
                                        timeout=60, env=runner_environment())
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                actual = json.loads(op.read_text())["queries"]
                self.assertTrue(all(q["ok"] for q in actual), actual)
                return {q["id"]: q for q in actual}

            setup = list(commands)
            if backend == "native":
                for c in candidates:
                    setup.extend(native_builds[c["id"]]["commands"])
            else:
                exports = invoke("source", commands, [{"id": c["id"], "cypher": c["source_query"]} for c in candidates])
                for c in candidates:
                    statements, _ = materialization_commands(c, exports[c["id"]], folder)
                    setup.extend(statements)
            queries = []
            for index, values in enumerate(parameter_values):
                for mode, text in [("baseline", original["cypher"])] + [(q["id"], q["cypher"]) for q in prepared["jobs"]]:
                    sql, _ = instantiate_query(text, {"parameter_types": original["parameter_types"]}, values, owner, specialize=True)
                    queries.append({"id": str(index) + ":" + mode, "cypher": sql})
            result = invoke("compare", setup, queries)
            for index in range(len(parameter_values)):
                for query in prepared["jobs"]:
                    self.assertEqual(result[str(index) + ":baseline"]["rows"], result[str(index) + ":" + query["id"]]["rows"], (owner, index, query["id"]))
            return [result[str(i) + ":baseline"]["rows"] for i in range(len(parameter_values))]

    def test_bi3_multiple_tags_of_one_class_do_not_duplicate_messages(self):
        commands = [
            "CREATE NODE TABLE PERSON(id INT64,PRIMARY KEY(id))",
            "CREATE NODE TABLE PLACE(id INT64,name STRING,PRIMARY KEY(id))",
            "CREATE NODE TABLE FORUM(id INT64,title STRING,creationDate TIMESTAMP,PRIMARY KEY(id))",
            "CREATE NODE TABLE POST(id INT64,PRIMARY KEY(id))",
            "CREATE NODE TABLE COMMENT(id INT64,PRIMARY KEY(id))",
            "CREATE NODE TABLE TAG(id INT64,name STRING,PRIMARY KEY(id))",
            "CREATE NODE TABLE TAGCLASS(id INT64,name STRING,PRIMARY KEY(id))",
            "CREATE REL TABLE ISLOCATEDIN(FROM PERSON TO PLACE)",
            "CREATE REL TABLE ISPARTOF(FROM PLACE TO PLACE)",
            "CREATE REL TABLE HASMODERATOR(FROM FORUM TO PERSON)",
            "CREATE REL TABLE CONTAINEROF(FROM FORUM TO POST)",
            "CREATE REL TABLE HASTAG(FROM COMMENT TO TAG,FROM POST TO TAG)",
            "CREATE REL TABLE HASTYPE(FROM TAG TO TAGCLASS)",
            "CREATE REL TABLE REPLYOF(FROM COMMENT TO COMMENT,FROM COMMENT TO POST)",
            "CREATE (:PLACE {id:1,name:'China'}),(:PLACE {id:2,name:'Germany'}),(:PLACE {id:11,name:'cityC'}),(:PLACE {id:12,name:'cityG'})",
            "CREATE (:POST {id:100}),(:POST {id:200}),(:COMMENT {id:101}),(:COMMENT {id:102})",
            "CREATE (:TAGCLASS {id:1,name:'classA'}),(:TAGCLASS {id:2,name:'classB'})",
        ]
        for person in (1, 2):
            commands.extend([
                f"CREATE (:PERSON {{id:{person}}}),(:FORUM {{id:{person*10},title:'forum{person}',creationDate:CAST('2011-01-01','TIMESTAMP')}})",
                f"MATCH (p:PERSON),(c:PLACE) WHERE p.id={person} AND c.id={10+person} CREATE (p)-[:ISLOCATEDIN]->(c)",
                f"MATCH (c:PLACE),(n:PLACE) WHERE c.id={10+person} AND n.id={person} CREATE (c)-[:ISPARTOF]->(n)",
                f"MATCH (f:FORUM),(p:PERSON) WHERE f.id={person*10} AND p.id={person} CREATE (f)-[:HASMODERATOR]->(p)",
                f"MATCH (f:FORUM),(p:POST) WHERE f.id={person*10} AND p.id={person*100} CREATE (f)-[:CONTAINEROF]->(p)",
            ])
        for tag in (1, 2, 3):
            cls = 2 if tag == 3 else 1
            commands.extend([f"CREATE (:TAG {{id:{tag},name:'tag{tag}'}})",
                             f"MATCH (t:TAG),(c:TAGCLASS) WHERE t.id={tag} AND c.id={cls} CREATE (t)-[:HASTYPE]->(c)"])
        for message, tag in ((100, 1), (100, 2), (101, 1), (101, 2), (102, 3), (200, 1)):
            label = "POST" if message in (100, 200) else "COMMENT"
            commands.append(f"MATCH (m:{label}),(t:TAG) WHERE m.id={message} AND t.id={tag} CREATE (m)-[:HASTAG]->(t)")
        commands.extend(["MATCH (c:COMMENT),(p:POST) WHERE c.id=101 AND p.id=100 CREATE (c)-[:REPLYOF]->(p)",
                         "MATCH (c:COMMENT),(p:COMMENT) WHERE c.id=102 AND p.id=101 CREATE (c)-[:REPLYOF]->(p)"])
        values = [{"country": country, "tagClass": cls} for country, cls in
                  (("China", "classA"), ("China", "classB"), ("Germany", "classA"), ("missing", "classA"))]
        rows = self.compare_fixture("bi3", commands, values)
        self.assertEqual([[[r[0], r[-1]] for r in batch] for batch in rows], [[[10, 2]], [[10, 1]], [[20, 1]], []])
        self.assertEqual(self.compare_fixture("bi3", commands, values, backend="native"), rows)

    def test_bi4_online_top_forums_keep_zero_message_members_and_sum_across_forums(self):
        commands = [
            "CREATE NODE TABLE PERSON(id INT64,firstName STRING,lastName STRING,creationDate TIMESTAMP,PRIMARY KEY(id))",
            "CREATE NODE TABLE PLACE(id INT64,name STRING,PRIMARY KEY(id))",
            "CREATE NODE TABLE FORUM(id INT64,creationDate TIMESTAMP,PRIMARY KEY(id))",
            "CREATE NODE TABLE POST(id INT64,PRIMARY KEY(id))",
            "CREATE NODE TABLE COMMENT(id INT64,PRIMARY KEY(id))",
            "CREATE REL TABLE ISLOCATEDIN(FROM PERSON TO PLACE)",
            "CREATE REL TABLE ISPARTOF(FROM PLACE TO PLACE)",
            "CREATE REL TABLE HASMEMBER(FROM FORUM TO PERSON)",
            "CREATE REL TABLE CONTAINEROF(FROM FORUM TO POST)",
            "CREATE REL TABLE HASCREATOR(FROM COMMENT TO PERSON,FROM POST TO PERSON)",
            "CREATE REL TABLE REPLYOF(FROM COMMENT TO COMMENT,FROM COMMENT TO POST)",
            "CREATE (:PLACE {id:1,name:'China'}),(:PLACE {id:11,name:'city'})",
            "MATCH (c:PLACE),(n:PLACE) WHERE c.id=11 AND n.id=1 CREATE (c)-[:ISPARTOF]->(n)",
            "CREATE (:FORUM {id:100,creationDate:CAST('2011-01-01','TIMESTAMP')}),(:FORUM {id:101,creationDate:CAST('2012-01-01','TIMESTAMP')})",
        ]
        for person in (1, 2, 3):
            commands.extend([f"CREATE (:PERSON {{id:{person},firstName:'F{person}',lastName:'L{person}',creationDate:CAST('2010-01-01','TIMESTAMP')}})",
                             f"MATCH (p:PERSON),(c:PLACE) WHERE p.id={person} AND c.id=11 CREATE (p)-[:ISLOCATEDIN]->(c)"])
        for forum, person in ((100, 1), (100, 2), (101, 1), (101, 3)):
            commands.append(f"MATCH (f:FORUM),(p:PERSON) WHERE f.id={forum} AND p.id={person} CREATE (f)-[:HASMEMBER]->(p)")
        for post, forum, person in ((1000, 100, 1), (1001, 101, 1), (1002, 101, 3)):
            commands.extend([f"CREATE (:POST {{id:{post}}})",
                             f"MATCH (f:FORUM),(p:POST) WHERE f.id={forum} AND p.id={post} CREATE (f)-[:CONTAINEROF]->(p)",
                             f"MATCH (m:POST),(p:PERSON) WHERE m.id={post} AND p.id={person} CREATE (m)-[:HASCREATOR]->(p)"])
        commands.extend(["CREATE (:COMMENT {id:2000})",
                         "MATCH (c:COMMENT),(p:PERSON) WHERE p.id=1 CREATE (c)-[:HASCREATOR]->(p)",
                         "MATCH (c:COMMENT),(p:POST) WHERE p.id=1000 CREATE (c)-[:REPLYOF]->(p)"])
        values = [{"date": date} for date in ("2010-01-01", "2011-06-01", "2013-01-01")]
        rows = self.compare_fixture("bi4", commands, values)
        self.assertEqual([[r[0], r[-1]] for r in rows[0]], [[1, 3], [3, 1], [2, 0]])
        self.assertEqual([[r[0], r[-1]] for r in rows[1]], [[1, 1], [3, 1]])
        self.assertEqual(rows[2], [])
        self.assertEqual(self.compare_fixture("bi4", commands, values, backend="native"), rows)

    def test_bi11_nonzero_triangles_keep_inclusive_timestamps_and_country_parameters(self):
        commands = [
            "CREATE NODE TABLE PERSON(id INT64,PRIMARY KEY(id))",
            "CREATE NODE TABLE PLACE(id INT64,name STRING,PRIMARY KEY(id))",
            "CREATE REL TABLE ISLOCATEDIN(FROM PERSON TO PLACE, MANY_ONE)",
            "CREATE REL TABLE ISPARTOF(FROM PLACE TO PLACE, MANY_ONE)",
            "CREATE REL TABLE KNOWS(FROM PERSON TO PERSON,creationDate TIMESTAMP)",
            "CREATE (:PLACE {id:1,name:'China'}),(:PLACE {id:2,name:'Germany'}),(:PLACE {id:3,name:''}),(:PLACE {id:11,name:'cityC'}),(:PLACE {id:12,name:'cityG'}),(:PLACE {id:13,name:'cityE'})",
            "MATCH (c:PLACE),(n:PLACE) WHERE c.id=11 AND n.id=1 CREATE (c)-[:ISPARTOF]->(n)",
            "MATCH (c:PLACE),(n:PLACE) WHERE c.id=12 AND n.id=2 CREATE (c)-[:ISPARTOF]->(n)",
            "MATCH (c:PLACE),(n:PLACE) WHERE c.id=13 AND n.id=3 CREATE (c)-[:ISPARTOF]->(n)",
        ]
        for person in range(1, 12):
            commands.append(f"CREATE (:PERSON {{id:{person}}})")
            if person not in (7, 11):
                city = 11 if person <= 3 else 12 if person <= 6 else 13
                commands.append(f"MATCH (p:PERSON),(c:PLACE) WHERE p.id={person} AND c.id={city} CREATE (p)-[:ISLOCATEDIN]->(c)")
        for a, b, date in ((1, 2, "2011-01-01"), (2, 3, "2012-01-01"), (1, 3, "2011-06-01"),
                           (4, 5, "2011-01-01"), (5, 6, "2012-01-01"), (4, 6, "2011-06-01"),
                           (1, 7, "2011-06-01"), (2, 7, "2011-06-01"),
                           (8, 9, "2011-06-01"), (9, 10, "2011-06-01"), (8, 10, "2011-06-01"),
                           (8, 11, "2011-06-01"), (9, 11, "2011-06-01")):
            commands.append(f"MATCH (a:PERSON),(b:PERSON) WHERE a.id={a} AND b.id={b} CREATE (a)-[:KNOWS {{creationDate:CAST('{date}','TIMESTAMP')}}]->(b)")
        values = [{"country": country, "startDate": start, "endDate": end}
                  for country, start, end in (("China", "2011-01-01", "2012-01-01"),
                                             ("Germany", "2011-01-01", "2012-01-01"),
                                             ("China", "2011-01-02", "2012-01-01"),
                                             ("China", "2011-01-01", "2011-12-31"),
                                             ("missing", "2011-01-01", "2012-01-01"),
                                             ("", "2011-01-01", "2012-01-01"))]
        rows = self.compare_fixture("bi11", commands, values)
        # The valid empty-name country has one triangle. A second triangle
        # through person 11 has no country path and must remain excluded.
        self.assertEqual(rows, [[[1]], [[1]], [[0]], [[0]], [[0]], [[1]]])
        self.assertEqual(self.compare_fixture("bi11", commands, values, backend="native"), rows)

    def test_bi14_preserves_both_knows_directions_and_missing_interactions(self):
        commands = [
            "CREATE NODE TABLE PERSON(id INT64,PRIMARY KEY(id))",
            "CREATE NODE TABLE PLACE(id INT64,name STRING,PRIMARY KEY(id))",
            "CREATE NODE TABLE POST(id INT64,PRIMARY KEY(id))",
            "CREATE NODE TABLE COMMENT(id INT64,PRIMARY KEY(id))",
            "CREATE REL TABLE ISLOCATEDIN(FROM PERSON TO PLACE)",
            "CREATE REL TABLE ISPARTOF(FROM PLACE TO PLACE)",
            "CREATE REL TABLE KNOWS(FROM PERSON TO PERSON)",
            "CREATE REL TABLE HASCREATOR(FROM COMMENT TO PERSON,FROM POST TO PERSON)",
            "CREATE REL TABLE REPLYOF(FROM COMMENT TO COMMENT,FROM COMMENT TO POST)",
            "CREATE REL TABLE LIKES(FROM PERSON TO COMMENT,FROM PERSON TO POST)",
            "CREATE (:PLACE {id:1,name:'China'}),(:PLACE {id:2,name:'Germany'})",
        ]
        for person in range(1, 5):
            country = 1 if person in (1, 3) else 2
            commands.extend([f"CREATE (:PERSON {{id:{person}}}),(:PLACE {{id:{10+person},name:'city{person}'}})",
                             f"MATCH (p:PERSON),(c:PLACE) WHERE p.id={person} AND c.id={10+person} CREATE (p)-[:ISLOCATEDIN]->(c)",
                             f"MATCH (c:PLACE),(n:PLACE) WHERE c.id={10+person} AND n.id={country} CREATE (c)-[:ISPARTOF]->(n)"])
        for a, b in ((1, 2), (4, 3)):
            commands.append(f"MATCH (a:PERSON),(b:PERSON) WHERE a.id={a} AND b.id={b} CREATE (a)-[:KNOWS]->(b)")
        commands.extend([
            "CREATE (:POST {id:20}),(:COMMENT {id:11})",
            "MATCH (m:POST),(p:PERSON) WHERE m.id=20 AND p.id=2 CREATE (m)-[:HASCREATOR]->(p)",
            "MATCH (m:COMMENT),(p:PERSON) WHERE m.id=11 AND p.id=1 CREATE (m)-[:HASCREATOR]->(p)",
            "MATCH (m:COMMENT),(p:POST) WHERE m.id=11 AND p.id=20 CREATE (m)-[:REPLYOF]->(p)",
            "MATCH (p:PERSON),(m:POST) WHERE p.id=1 AND m.id=20 CREATE (p)-[:LIKES]->(m)",
        ])
        values = [
            {"country1": "China", "country2": "Germany"}, {"country1": "Germany", "country2": "China"},
            {"country1": "China", "country2": "missing"}]
        rows = self.compare_fixture("bi14a", commands, values)
        self.assertEqual(rows, [[[1, 2, "city1", 14], [3, 4, "city3", 0]],
                                [[2, 1, "city2", 2], [4, 3, "city4", 0]], []])
        self.assertEqual(self.compare_fixture("bi14a", commands, values, backend="native"), rows)

    def test_bi5_and_bi6_reuse_manual_counts_for_changed_parameters_and_zero_rows(self):
        from myscripts.measure_index_runtime import row_realizations, materialization_commands
        base = shared_workload({"bi5", "bi6"})
        enum, prepared = manual.make_row_workload(base)
        physical, _ = row_realizations(enum)
        needed = {cid for p in prepared["pending_plans"] for cid in p["explicit_views"]}
        candidates = [c for c in physical["candidates"] if c["id"] in needed]
        commands = [
            "CREATE NODE TABLE PERSON(id INT64,PRIMARY KEY(id))",
            "CREATE NODE TABLE COMMENT(id INT64,PRIMARY KEY(id))",
            "CREATE NODE TABLE POST(id INT64,PRIMARY KEY(id))",
            "CREATE NODE TABLE TAG(id INT64,name STRING,PRIMARY KEY(id))",
            "CREATE REL TABLE HASCREATOR(FROM COMMENT TO PERSON,FROM POST TO PERSON)",
            "CREATE REL TABLE LIKES(FROM PERSON TO COMMENT,FROM PERSON TO POST)",
            "CREATE REL TABLE HASTAG(FROM COMMENT TO TAG,FROM POST TO TAG)",
            "CREATE REL TABLE REPLYOF(FROM COMMENT TO COMMENT,FROM COMMENT TO POST)",
            "CREATE (:PERSON {id:1}),(:PERSON {id:2}),(:PERSON {id:3}),(:PERSON {id:4})",
            "CREATE (:POST {id:100}),(:POST {id:101}),(:POST {id:200}),(:POST {id:201}),(:POST {id:400})",
            "CREATE (:COMMENT {id:300})",
            "CREATE (:TAG {id:1,name:'hot'}),(:TAG {id:2,name:'cold'})",
        ]
        for message, person in ((100, 1), (101, 1), (200, 2), (201, 2), (300, 3), (400, 4)):
            label = "COMMENT" if message == 300 else "POST"
            commands.append(f"MATCH (m:{label}),(p:PERSON) WHERE m.id={message} AND p.id={person} CREATE (m)-[:HASCREATOR]->(p)")
            tag = 2 if message in (200, 201) else 1
            commands.append(f"MATCH (m:{label}),(t:TAG) WHERE m.id={message} AND t.id={tag} CREATE (m)-[:HASTAG]->(t)")
        for person, message in ((2, 100), (2, 101), (3, 200), (3, 201), (4, 200)):
            commands.append(f"MATCH (p:PERSON),(m:POST) WHERE p.id={person} AND m.id={message} CREATE (p)-[:LIKES]->(m)")
        # Exercise positive native values on both concrete message labels,
        # while POST 400 retains the no-summary/presence=false case.
        commands.append("MATCH (p:PERSON),(m:COMMENT) WHERE p.id=4 AND m.id=300 CREATE (p)-[:LIKES]->(m)")
        commands.append("MATCH (c:COMMENT),(p:POST) WHERE c.id=300 AND p.id=100 CREATE (c)-[:REPLYOF]->(p)")
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)

            def invoke(name, setup, queries):
                ip, op = folder / (name + ".json"), folder / (name + "-out.json")
                ip.write_text(json.dumps({"commands": setup, "queries": queries}))
                result = subprocess.run([str(RUNNER), str(ip), str(op)], capture_output=True, text=True,
                                        timeout=60, env=runner_environment())
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                actual = json.loads(op.read_text())["queries"]
                self.assertTrue(all(q["ok"] for q in actual), actual)
                return {q["id"]: q for q in actual}

            exports = invoke("source", commands, [{"id": c["id"], "cypher": c["source_query"]} for c in candidates])
            setup = list(commands)
            for c in candidates:
                statements, _ = materialization_commands(c, exports[c["id"]], folder)
                setup.extend(statements)
            jobs = {q["id"]: q for q in prepared["jobs"]}
            queries = []
            for q in base["input"]["queries"]:
                for value in ("hot", "cold", "missing"):
                    variants = [("baseline", q["cypher"])] + [(p["id"], jobs[p["id"]]["cypher"])
                        for p in prepared["pending_plans"] if p["query_id"] == q["id"]]
                    for mode, text in variants:
                        sql, _ = instantiate_query(text, {"parameter_types": {"tag": "STRING"}}, {"tag": value}, q["id"], specialize=True)
                        queries.append({"id": q["id"] + "-" + value + "-" + mode, "cypher": sql})
            result = invoke("compare", setup, queries)
            for q in base["input"]["queries"]:
                for value in ("hot", "cold", "missing"):
                    prefix = q["id"] + "-" + value
                    for plan in prepared["pending_plans"]:
                        if plan["query_id"] == q["id"]:
                            self.assertEqual(result[prefix + "-baseline"]["rows"],
                                             result[prefix + "-" + plan["id"]]["rows"], (prefix, plan["id"]))
            self.assertEqual(result["bi6-shared-hot-baseline"]["rows"], [[1, 3], [3, 0], [4, 0]])
            self.assertEqual(result["bi5-shared-hot-baseline"]["rows"],
                             [[1, 1, 2, 2, 24], [3, 0, 1, 1, 11], [4, 0, 0, 1, 1]])
            for owner in ("bi5", "bi6"):
                native = self.compare_fixture(owner, commands, [{"tag": tag} for tag in ("hot", "cold", "missing")], backend="native")
                self.assertEqual(native, [result[owner + "-shared-" + tag + "-baseline"]["rows"] for tag in ("hot", "cold", "missing")])


if __name__ == "__main__":
    unittest.main()
