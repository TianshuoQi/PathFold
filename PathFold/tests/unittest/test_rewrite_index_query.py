import copy
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from myscripts.rewrite_index_query import render_query, query_stages, replace_tokens, signature

ROOT = Path(__file__).resolve().parents[2]
RUNNER = Path(os.environ.get("NEUG_INDEX_FIXTURE_RUNNER", str(ROOT / "build/tests/unittest/index_rewrite_fixture_runner")))
def quoted(s):
    return s.replace("@", chr(96))

def expr(binding):
    return {"kind": 1, "binding": binding, "name": "", "cypher": quoted("@"+binding+"@"),
            "children": [], "nullable": True, "type": "NODE"}

def aggregate(binding=None):
    return {"kind": 5, "binding": "", "name": "COUNT", "type": "INT64", "nullable": False,
            "children": [expr(binding)] if binding else [],
            "cypher": "COUNT(" + (quoted("@"+binding+"@") if binding else "*") + ")"}

def count_fixture():
    def make(cid, relation, otherlabel, other, stage):
        cand = {"id": cid, "kind": 1, "keys": ["n0"], "columns": [
            {"kind": 1, "structural_key": "rows", "type": "INT64"}],
            "nodes": [{"binding": "n0", "labels": ["Message"]}, {"binding": "n1", "labels": [otherlabel]}],
            "source_query": f"MATCH (x:{otherlabel})-[:{relation}]->(m:Message) RETURN m AS key_0, COUNT(*) AS value_0",
            "storage": {"kind": "vertex"}, "validation": {
                "semantic_proof": "rule_checked_under_declared_contracts", "source_binding": "passed"}}
        like = stage == 0
        pred = {"kind": 4, "binding": "", "name": "=", "cypher": quoted("@_tag@.@name@ = 'Music'"),
                "children": [{"kind": 2, "binding": "_tag", "name": "name", "cypher": quoted("@_tag@.@name@"), "children": []}]}
        ns = [{"binding": "_m", "labels": ["Message"]}]
        rs, clauses = [], []
        if like:
            ns.extend([{"binding": "_tag", "labels": ["Tag"]}, {"binding": "_p", "labels": ["Person"]}])
            rs.extend([{"binding": "_tag_edge", "source": 0, "destination": 1, "types": ["HASTAG"], "directed": True, "recursive": False},
                       {"binding": "_creator", "source": 0, "destination": 2, "types": ["CREATOR"], "directed": True, "recursive": False}])
            clauses.append({"optional": False, "nodes": [0, 1, 2], "relationships": [0, 1], "predicates": [pred]})
        ns.append({"binding": other, "labels": [otherlabel]})
        rs.append({"binding": "_edge" + str(stage), "source": len(ns) - 1, "destination": 0,
                   "types": [relation], "directed": True, "recursive": False})
        clauses.append({"optional": True, "nodes": [0, len(ns) - 1], "relationships": [len(rs) - 1], "predicates": []})
        read = {"optional": True, "clause": len(clauses) - 1, "covered_relationships": [len(rs) - 1],
                "bindings": {"_m": "n0", other: "n1", "_edge" + str(stage): "e0"},
                "columns": {"rows": 0}, "match_predicates": [], "no_match_projections": {}}
        outputs = [expr("_p"), expr("_m")]
        if not like:
            outputs.append(expr("COUNT(_liker)"))
        outputs.append(aggregate(other))
        use = {"scope": "local", "source": f"test/0/{stage}", "candidate_ids": [cid], "reads": [read],
               "aliases": {"_m": "message", "_p": "person", "_tag": "tag", other: "liker" if like else "reply"},
               "remaining_relationships": [0, 1] if like else [], "remaining_filters": [pred] if like else [],
               "outputs": outputs, "distinct": False,
               "recoveries": [{"aggregate": aggregate(other), "rule": "R2b", "reads": [0],
                               "required_columns": ["rows"], "no_match_operand": {
                                   "kind": 0, "name": "NULL", "nullable": True, "binding": "", "children": [], "cypher": "NULL"}}],
               "query_part": {"nodes": ns, "relationships": rs, "clauses": clauses,
                              "input_bindings": [] if like else ["_p", "_m", "COUNT(_liker)"]}}
        return cand, use
    likes, lu = make("likes", "LIKES", "Person", "_liker", 0)
    replies, ru = make("replies", "REPLYOF", "Message", "_reply", 1)
    query = """MATCH (tag:Tag {name:'Music'})<-[:HASTAG]-(message:Message)-[:CREATOR]->(person:Person)
OPTIONAL MATCH (message)<-[:LIKES]-(liker:Person)
WITH person, message, count(liker) AS likeCount
OPTIONAL MATCH (message)<-[:REPLYOF]-(reply:Message)
WITH person, message, likeCount, count(reply) AS replyCount
RETURN message.id AS id,likeCount,replyCount ORDER BY id"""
    access = {cid: {"row_label": cid + "Rows", "key_relationship_types": [cid + "Ref"],
                    "value_properties": ["value_0"]} for cid in ("likes", "replies")}
    return query, [lu, ru], access, {"likes": likes, "replies": replies}

class RewriteUnitTests(unittest.TestCase):
    def test_two_stages_keep_grouping_and_padding(self):
        q,u,a,c=count_fixture();r=render_query(q,u,a,c,stage_count=3)
        self.assertEqual(r["status"],"rewritten",r)
        self.assertEqual(r["explicit_views"],["likes","replies"])
        self.assertEqual(r["read_use_count"],2)
        self.assertEqual(r["cypher"].count("OPTIONAL MATCH"),2)
        self.assertIn("WITH person, message, likeCount,",r["cypher"])
        self.assertIn("THEN 0 ELSE",r["cypher"])
        self.assertNotIn("COALESCE",r["cypher"])

    def test_case_sensitive_identifiers_and_literal_content(self):
        r=replace_tokens("count(p) + COUNT(P) + 'COUNT(p)' + COUNT(p.name)",{signature("COUNT(p)"):"view.value"})
        self.assertEqual(r,"(view.value) + COUNT(P) + 'COUNT(p)' + COUNT(p.name)")
        self.assertNotEqual(signature("COUNT(p.name)"),signature("COUNT(p.Name)"))
        self.assertNotEqual(signature("COUNT(p.desc)"),signature("COUNT(p.DESC)"))
        self.assertEqual(replace_tokens(quoted("@_x@.@_x@"),{},{"_x":"live"}),quoted("@live@.@_x@"))

    def test_scope_boundaries_ignore_quoted_and_commented_keywords(self):
        s=query_stages("MATCH (p:P) WITH p, 'WITH,RETURN' AS x /* RETURN p */ RETURN p.id AS id")
        self.assertEqual(len(s),2);self.assertEqual(len(s[0]["items"]),2)

    def test_independent_same_stage_uses_cannot_be_merged(self):
        q,u,a,c=count_fixture();u[1]["source"]=u[0]["source"];r=render_query(q,u,a,c)
        self.assertEqual(r["status"],"unsupported");self.assertIn("jointly proved",r["reason"])

    def test_optional_partial_clause_and_missing_metadata_rejected(self):
        q,u,a,c=count_fixture();bad=copy.deepcopy(u)
        bad[0]["query_part"]["clauses"][1]["relationships"].append(0)
        self.assertEqual(render_query(q,bad,a,c)["status"],"unsupported")
        del u[0]["query_part"]
        self.assertEqual(render_query(q,u,a,c)["status"],"unsupported")

    def test_result_names_are_explicitly_restored_from_baseline(self):
        q,u,a,c=count_fixture();r=render_query(q,u,a,c,output_columns=["_12_message.id","likeCount","replyCount"])
        self.assertEqual(r["status"],"rewritten",r)
        self.assertIn(quoted("message.id AS @_12_message.id@"),r["cypher"])
        self.assertIn(quoted("ORDER BY @_12_message.id@"),r["cypher"])

    def test_result_name_restoration_renames_projected_expressions_and_aliases(self):
        q="MATCH (forum:Forum) RETURN forum.id, count(*) AS n ORDER BY n DESC, forum.id ASC LIMIT 20"
        result=render_query(q,[],{},{},output_columns=["_12_forum.id","total"])
        self.assertEqual(result["status"],"rewritten",result)
        self.assertIn(quoted("ORDER BY @total@ DESC, @_12_forum.id@ ASC LIMIT 20"),result["cypher"])

    def test_result_alias_does_not_rename_property_names_functions_or_literals(self):
        q="MATCH (p:P) RETURN p AS n, p.id AS id, count(*) AS count ORDER BY n.id, id, count, count(*), 'id'"
        result=render_query(q,[],{},{},output_columns=["node","value","total"])
        self.assertEqual(result["status"],"rewritten",result)
        self.assertIn(quoted("ORDER BY @node@.id, @value@, @total@, @total@, 'id'"),result["cypher"])

    def test_result_aliases_take_precedence_over_same_named_input_variables(self):
        q="MATCH (a:P),(b:P) RETURN a AS b,b AS a ORDER BY a.id,b.id"
        result=render_query(q,[],{},{},output_columns=["first","second"])
        self.assertEqual(result["status"],"rewritten",result)
        self.assertIn(quoted("ORDER BY @second@.id,@first@.id"),result["cypher"])

    def test_prefix_row_alias_avoids_an_existing_query_binding(self):
        q,u,a,c=count_fixture()
        q=replace_tokens(q,{}, {"message":"__iv_prefix"})
        u[1]["aliases"]["_m"]="__iv_prefix"
        boundary=query_stages(q)[0]["tail"]
        c["prefix"]={"id":"prefix","kind":5,"keys":["key_0","key_1"],
            "nodes":[{"binding":"key_0","labels":["Person"]},{"binding":"key_1","labels":["Message"]}],
            "columns":[{"kind":0,"type":"INT64"}]}
        a["prefix"]={"row_label":"prefixRows","key_relationship_types":["prefixPerson","prefixMessage"]}
        prefix={"scope":"prefix","source":"test/0/0","replaced_through_part":0,
            "candidate_ids":["prefix"],"reads":[{"bindings":{"_p":"key_0","_m":"key_1"}}],
            "residual_query":"WITH key_0 AS person,key_1 AS __iv_prefix,value_0 AS likeCount\n"+q[boundary:]}
        result=render_query(q,[prefix,u[1]],a,c)
        self.assertEqual(result["status"],"rewritten",result)
        self.assertIn(quoted("(@__iv_prefix_1@:@prefixRows@)"),result["cypher"])
        self.assertIn(quoted("(@__iv_prefix@:@Message@)"),result["cypher"])

    def test_output_alias_follows_an_eof_line_comment_on_a_new_line(self):
        q,u,a,c=count_fixture()
        q=q.replace(" ORDER BY id", " // original EOF comment")
        result=render_query(q,u,a,c,output_columns=["id","likeCount","replyCount"])
        self.assertEqual(result["status"],"rewritten",result)
        self.assertIn(quoted("// original EOF comment\n AS @replyCount@"),result["cypher"])

@unittest.skipUnless(RUNNER.exists(),"Build index_rewrite_fixture_runner for engine execution checks")
class RewriteExecutionTests(unittest.TestCase):
    def test_native_prefix_preserves_order_by_when_unaliased_output_is_restored(self):
        from myscripts.index_native_materialization import native_realizations
        _, _, _, candidates = count_fixture()
        candidate = candidates['likes']
        candidate.update(kind=5, definition_key='likes')
        query = ('MATCH (message:Message)<-[:LIKES]-(liker:Person) '
                 'RETURN message.id,count(liker) AS n ORDER BY n DESC,message.id ASC LIMIT 100')
        use = {'scope': 'prefix', 'source': 'test/0/0', 'replaced_through_part': 0,
               'candidate_ids': ['likes'], 'definitions': ['likes'], 'reads': [{'bindings': {'_m': 'n0'}}],
               'residual_query': 'WITH key_0 AS message,value_0 AS n\n'
                                 'RETURN message.id AS `message.id`,n AS n\n'
                                 'ORDER BY `n` DESC,`message.id` ASC\nLIMIT 100'}
        native, accesses, builds, rejected = native_realizations(
            {'candidates': [candidate], 'uses': [use]}, {'Message': 'id', 'Person': 'id'})
        self.assertFalse(rejected)
        result = render_query(query, native['uses'], accesses,
                              {c['id']: c for c in native['candidates']}, stage_count=1)
        self.assertEqual(result['status'], 'rewritten', result)
        rows = self.run_job(self.commands() + builds['likes-native']['commands'],
                            [{'id': 'baseline', 'cypher': query}, {'id': 'prefix', 'cypher': result['cypher']}])
        self.assertEqual(rows['baseline'], [[1, 2], [3, 1]])
        self.assertEqual(rows['prefix'], rows['baseline'])
        native['uses'][0]['residual_query'] = native['uses'][0]['residual_query'].replace('LIMIT 100', 'LIMIT 1')
        malformed = render_query(query, native['uses'], accesses, {c['id']: c for c in native['candidates']})
        self.assertEqual(malformed['status'], 'unsupported')

    def test_native_fill_counts_preserve_optional_zero_groups_and_duplicate_outer_rows(self):
        from myscripts.index_native_materialization import native_realizations
        query, uses, _, candidates = count_fixture()
        for candidate in candidates.values():
            candidate['definition_key'] = candidate['id']
        for use in uses:
            use['definitions'] = use['candidate_ids']
        native, accesses, builds, rejected = native_realizations(
            {'candidates': list(candidates.values()), 'uses': uses},
            {'Person': 'id', 'Message': 'id', 'Tag': 'id'})
        self.assertFalse(rejected)
        native_candidates = {candidate['id']: candidate for candidate in native['candidates']}
        rewritten = render_query(query, native['uses'], accesses, native_candidates, stage_count=3)
        self.assertEqual(rewritten['status'], 'rewritten', rewritten)
        commands = self.commands()
        for build in builds.values():
            commands.extend(build['commands'])
        rows = self.run_job(commands, [{'id': 'baseline', 'cypher': query},
                                      {'id': 'native', 'cypher': rewritten['cypher']}])
        self.assertEqual(rows['baseline'], [[1, 4, 3], [2, 0, 0], [3, 1, 0]])
        self.assertEqual(rows['native'], rows['baseline'])

    def run_job(self, commands, queries):
        with tempfile.TemporaryDirectory() as tmp:
            ip,op=Path(tmp)/"input.json",Path(tmp)/"output.json"
            ip.write_text(json.dumps({"commands":commands,"queries":queries}))
            p=subprocess.run([str(RUNNER),str(ip),str(op)],capture_output=True,text=True,timeout=45)
            self.assertEqual(p.returncode,0,p.stdout+p.stderr)
            rows=json.loads(op.read_text())["queries"]
            for row in rows:self.assertTrue(row["ok"],row)
            return {row["id"]:row["rows"] for row in rows}

    def commands(self):
        c=["CREATE NODE TABLE Person(id INT64, PRIMARY KEY(id))",
           "CREATE NODE TABLE Message(id INT64, PRIMARY KEY(id))",
           "CREATE NODE TABLE Tag(id INT64,name STRING,PRIMARY KEY(id))",
           "CREATE REL TABLE LIKES(FROM Person TO Message)",
           "CREATE REL TABLE REPLYOF(FROM Message TO Message)",
           "CREATE REL TABLE HASTAG(FROM Message TO Tag)",
           "CREATE REL TABLE CREATOR(FROM Message TO Person)"]
        c += [f"CREATE (:Person {{id:{i}}})" for i in (1,2,3)]
        c += [f"CREATE (:Message {{id:{i}}})" for i in (1,2,3,10,11,12)]
        c += [f"CREATE (:Tag {{id:{i},name:'Music'}})" for i in (1,2)]
        for sl,s,r,dl,d in [
            ("Message",1,"HASTAG","Tag",1),("Message",1,"HASTAG","Tag",2),
            ("Message",2,"HASTAG","Tag",1),("Message",3,"HASTAG","Tag",1),
            ("Message",1,"CREATOR","Person",1),("Message",2,"CREATOR","Person",1),
            ("Message",3,"CREATOR","Person",1),("Person",2,"LIKES","Message",1),
            ("Person",3,"LIKES","Message",1),("Person",3,"LIKES","Message",3),
            ("Message",10,"REPLYOF","Message",1),("Message",11,"REPLYOF","Message",1),
            ("Message",12,"REPLYOF","Message",1)]:
            c.append(f"MATCH (a:{sl}),(b:{dl}) WHERE a.id={s} AND b.id={d} CREATE (a)-[:{r}]->(b)")
        return c

    def materialize(self,commands,candidates):
        rows=self.run_job(commands,[{"id":cid,"cypher":c["source_query"]} for cid,c in candidates.items()])
        out=list(commands)
        for cid,values in rows.items():
            out += [f"CREATE NODE TABLE {cid}Rows(id INT64,value_0 INT64,PRIMARY KEY(id))",
                    f"CREATE REL TABLE {cid}Ref(FROM {cid}Rows TO Message)"]
            for key,value in values:
                kid=json.loads(key)["id"]
                out.append(f"CREATE (:{cid}Rows {{id:{kid},value_0:{value}}})")
                out.append(f"MATCH (r:{cid}Rows),(m:Message) WHERE r.id={kid} AND m.id={kid} CREATE (r)-[:{cid}Ref]->(m)")
        return out

    def test_joint_materialization_preserves_duplicate_inputs_and_empty_optionals(self):
        q,u,a,c=count_fixture();r=render_query(q,u,a,c);self.assertEqual(r["status"],"rewritten",r)
        rows=self.run_job(self.materialize(self.commands(),c),
                          [{"id":"original","cypher":q},{"id":"joint","cypher":r["cypher"]}])
        self.assertEqual(rows["original"],[[1,4,3],[2,0,0],[3,1,0]])
        self.assertEqual(rows["joint"],rows["original"])

    def test_restored_result_names_keep_aggregate_order_by_in_scope(self):
        # BI3 orders an aggregate result by an unaliased graph property. Its
        # public baseline column name includes a binder identity; retaining
        # ORDER BY message.id after aliasing the projection loses message.
        q,u,a,c=count_fixture()
        q=q.replace("RETURN message.id AS id,likeCount,replyCount ORDER BY id",
                    "RETURN message.id,person.id,SUM(likeCount + replyCount) AS messageCount "
                    "ORDER BY messageCount DESC,message.id ASC LIMIT 20")
        result=render_query(q,u,a,c,output_columns=["_12_message.id","_8_person.id","messageCount"])
        self.assertEqual(result["status"],"rewritten",result)
        self.assertIn(quoted("ORDER BY @messageCount@ DESC,@_12_message.id@ ASC LIMIT 20"),result["cypher"])
        rows=self.run_job(self.materialize(self.commands(),c),[
            {"id":"original","cypher":q},{"id":"joint","cypher":result["cypher"]}])
        self.assertEqual(rows["original"],[[1,1,7],[3,1,1],[2,1,0]])
        self.assertEqual(rows["joint"],rows["original"])

    def test_generated_read_aliases_do_not_capture_original_graph_bindings(self):
        q,u,a,c=count_fixture()
        q=replace_tokens(q,{}, {"message":"__iv_read_0_0","person":"__iv_read_1_0"})
        for use in u:
            use["aliases"]["_m"]="__iv_read_0_0"
            use["aliases"]["_p"]="__iv_read_1_0"
        result=render_query(q,u,a,c)
        self.assertEqual(result["status"],"rewritten",result)
        self.assertIn(quoted("@__iv_read_0_0_1@"),result["cypher"])
        self.assertIn(quoted("@__iv_read_1_0_1@"),result["cypher"])
        rows=self.run_job(self.materialize(self.commands(),c),[
            {"id":"original","cypher":q},{"id":"joint","cypher":result["cypher"]}])
        self.assertEqual(rows["original"],[[1,4,3],[2,0,0],[3,1,0]])
        self.assertEqual(rows["joint"],rows["original"])

    def test_joint_materialization_keeps_real_null_operands_distinct_from_missing_group(self):
        q,u,a,c=count_fixture()
        operand="CASE WHEN liker.id=3 THEN NULL ELSE liker.id END"
        bound=quoted("CASE WHEN @_liker@.@id@=3 THEN NULL ELSE @_liker@.@id@ END")
        q=q.replace("count(liker)","count("+operand+")")
        c["likes"]["source_query"]=c["likes"]["source_query"].replace("COUNT(*)","COUNT(CASE WHEN x.id=3 THEN NULL ELSE x.id END)")
        c["likes"]["columns"][0]["kind"]=2
        u[0]["outputs"][-1]["cypher"]="COUNT("+bound+")"
        u[0]["recoveries"][0]["aggregate"]["cypher"]="COUNT("+bound+")"
        r=render_query(q,u,a,c);self.assertEqual(r["status"],"rewritten",r)
        rows=self.run_job(self.materialize(self.commands(),c),
                          [{"id":"original","cypher":q},{"id":"joint","cypher":r["cypher"]}])
        self.assertEqual(rows["original"],[[1,2,3],[2,0,0],[3,0,0]])
        self.assertEqual(rows["joint"],rows["original"])

    def test_three_materialized_aggregate_stages_execute_as_one_query(self):
        q,u,a,c=count_fixture()
        third=copy.deepcopy(u[1]);third["source"]="test/0/2"
        third["candidate_ids"]=["watches"]
        third["aliases"].pop("_reply");third["aliases"]["_watcher"]="watcher"
        third["outputs"]=[expr("_p"),expr("_m"),expr("COUNT(_liker)"),expr("COUNT(_reply)"),aggregate("_watcher")]
        third["recoveries"][0]["aggregate"]=aggregate("_watcher")
        third["reads"][0]["bindings"].pop("_reply")
        third["reads"][0]["bindings"]["_watcher"]="n1"
        third["query_part"]["nodes"][1]={"binding":"_watcher","labels":["Person"]}
        third["query_part"]["relationships"][0]["types"]=["WATCHES"]
        third["query_part"]["input_bindings"].append("COUNT(_reply)")
        c["watches"]=copy.deepcopy(c["likes"]);c["watches"]["id"]="watches"
        c["watches"]["source_query"]=c["likes"]["source_query"].replace("LIKES","WATCHES")
        a["watches"]={"row_label":"watchesRows","key_relationship_types":["watchesRef"]}
        q=q.replace("RETURN message.id AS id,likeCount,replyCount ORDER BY id",
            "OPTIONAL MATCH (message)<-[:WATCHES]-(watcher:Person) "
            "WITH person,message,likeCount,replyCount,COUNT(watcher) AS watchCount "
            "RETURN message.id AS id,likeCount,replyCount,watchCount ORDER BY id")
        commands=self.commands()+["CREATE REL TABLE WATCHES(FROM Person TO Message)",
            "MATCH (p:Person),(m:Message) WHERE p.id=2 AND m.id=1 CREATE (p)-[:WATCHES]->(m)",
            "MATCH (p:Person),(m:Message) WHERE p.id>=2 AND m.id=3 CREATE (p)-[:WATCHES]->(m)"]
        rewritten=render_query(q,u+[third],a,c,stage_count=4)
        self.assertEqual(rewritten["status"],"rewritten",rewritten)
        self.assertEqual(rewritten["read_use_count"],3)
        rows=self.run_job(self.materialize(commands,c),[
            {"id":"original","cypher":q},{"id":"joint","cypher":rewritten["cypher"]}])
        self.assertEqual(rows["original"],[[1,4,3,1],[2,0,0,0],[3,1,0,2]])
        self.assertEqual(rows["joint"],rows["original"])

    def test_materialized_prefix_composes_with_later_aggregate_view(self):
        q,u,a,c=count_fixture()
        first=query_stages(q)[0]
        prefix_source=q[:first["tail"]]+"\nRETURN person AS key_0,message AS key_1,likeCount AS value_0"
        prefix={"id":"prefix","kind":5,"keys":["key_0","key_1"],
                "nodes":[{"binding":"key_0","labels":["Person"]},{"binding":"key_1","labels":["Message"]}],
                "columns":[{"kind":0,"type":"INT64"}],"source_query":prefix_source}
        c["prefix"]=prefix
        prefix_use={"scope":"prefix","source":"test/0/0","replaced_through_part":0,
            "candidate_ids":["prefix"],"reads":[{"bindings":{"_p":"key_0","_m":"key_1"}}],
            "residual_query":"WITH key_0 AS person,key_1 AS message,value_0 AS likeCount\n"+q[first["tail"]:]}
        a["prefix"]={"row_label":"prefixRows","key_relationship_types":["prefixPerson","prefixMessage"]}
        source_rows=self.run_job(self.commands(),[{"id":"prefix","cypher":prefix_source}])["prefix"]
        commands=self.materialize(self.commands(),{"replies":c["replies"]})
        commands += ["CREATE NODE TABLE prefixRows(id INT64,value_0 INT64,PRIMARY KEY(id))",
                     "CREATE REL TABLE prefixPerson(FROM prefixRows TO Person)",
                     "CREATE REL TABLE prefixMessage(FROM prefixRows TO Message)"]
        for p,m,value in source_rows:
            person,message=json.loads(p)["id"],json.loads(m)["id"]
            commands.append(f"CREATE (:prefixRows {{id:{message},value_0:{value}}})")
            commands.append(f"MATCH (r:prefixRows),(p:Person) WHERE r.id={message} AND p.id={person} CREATE (r)-[:prefixPerson]->(p)")
            commands.append(f"MATCH (r:prefixRows),(m:Message) WHERE r.id={message} AND m.id={message} CREATE (r)-[:prefixMessage]->(m)")
        rewritten=render_query(q,[prefix_use,u[1]],a,c,stage_count=3)
        self.assertEqual(rewritten["status"],"rewritten",rewritten)
        rows=self.run_job(commands,[{"id":"original","cypher":q},{"id":"joint","cypher":rewritten["cypher"]}])
        self.assertEqual(rows["joint"],rows["original"])

    def test_atomic_r7_multiview_multiplies_counts_and_preserves_global_empty_group(self):
        _,uses,access,candidates=count_fixture()
        predicate={"kind":4,"name":"<=","binding":"","children":[],"cypher":quoted("@_m@.@id@<=3")}
        nodes=[{"binding":"_m","labels":["Message"]},
               {"binding":"_liker","labels":["Person"]},{"binding":"_reply","labels":["Message"]}]
        rels=[{"binding":"_like_edge","source":1,"destination":0,"types":["LIKES"],"directed":True,"recursive":False},
              {"binding":"_reply_edge","source":2,"destination":0,"types":["REPLYOF"],"directed":True,"recursive":False}]
        reads=copy.deepcopy([uses[0]["reads"][0],uses[1]["reads"][0]])
        for i,read in enumerate(reads):
            read["covered_relationships"]=[i];read["clause"]=i+1
        joint={"scope":"local","source":"test/0/0","candidate_ids":["likes","replies"],"reads":reads,
            "aliases":{"_m":"message","_liker":"liker","_reply":"reply"},"distinct":False,
            "remaining_relationships":[],"remaining_filters":[predicate],
            "outputs":[{"kind":2,"binding":"_m","name":"id","children":[],"cypher":quoted("@_m@.@id@")},aggregate()],
            "recoveries":[{"aggregate":aggregate(),"rule":"R7","reads":[0,1],"required_columns":["rows","rows"]}],
            "query_part":{"nodes":nodes,"relationships":rels,"input_bindings":[],"clauses":[
                {"optional":False,"nodes":[0],"relationships":[],"predicates":[predicate]},
                {"optional":True,"nodes":[0,1],"relationships":[0],"predicates":[]},
                {"optional":True,"nodes":[0,2],"relationships":[1],"predicates":[]}]}}
        original=("MATCH (message:Message) WHERE message.id<=3 "
                  "OPTIONAL MATCH (message)<-[:LIKES]-(liker:Person) "
                  "OPTIONAL MATCH (message)<-[:REPLYOF]-(reply:Message) "
                  "RETURN message.id AS id,COUNT(*) AS n ORDER BY id")
        rewritten=render_query(original,[joint],access,candidates)
        self.assertEqual(rewritten["status"],"rewritten",rewritten)
        commands=self.materialize(self.commands(),candidates)
        empty_original=original.replace("message.id<=3","message.id<0").replace("message.id AS id,","").replace(" ORDER BY id","")
        empty_use=copy.deepcopy(joint)
        empty_use["outputs"]=[aggregate()]
        empty_use["remaining_filters"][0]["cypher"]=quoted("@_m@.@id@<0")
        empty_rewrite=render_query(empty_original,[empty_use],access,candidates)
        self.assertEqual(empty_rewrite["status"],"rewritten",empty_rewrite)
        rows=self.run_job(commands,[{"id":"original","cypher":original},{"id":"joint","cypher":rewritten["cypher"]},
                                    {"id":"empty_original","cypher":empty_original},{"id":"empty_joint","cypher":empty_rewrite["cypher"]}])
        self.assertEqual(rows["original"],[[1,6],[2,1],[3,1]])
        self.assertEqual(rows["joint"],rows["original"])
        self.assertEqual(rows["empty_original"],[[0]])
        self.assertEqual(rows["empty_joint"],rows["empty_original"])

if __name__=="__main__":
    unittest.main()
