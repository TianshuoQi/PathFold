"""Plan-level elision of canonical relationship identity.

The compiler may skip canonical identity resolution for incoming expansions
only when no operator of the plan can observe relationship identity. Each
case below observes it in one specific way and must therefore resolve; the
controls read only properties and endpoints and must elide. Decisions are
read from the NEUG_LOG_EDGE_IDENTITY_ELISION log of a child process; rows
must be the same with elision on and off.
"""
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest

SETUP = [
    "CREATE NODE TABLE N(id INT64, PRIMARY KEY(id))",
    "CREATE REL TABLE R(FROM N TO N, w INT64)",
    "CREATE REL TABLE S(FROM N TO N, w INT64)",
    "CREATE (:N {id:1}),(:N {id:2}),(:N {id:3})",
    # Parallel R edges 1->2 and edges in both tables.
    "MATCH (a:N {id:1}),(b:N {id:2}) CREATE (a)-[:R {w:1}]->(b),(a)-[:R {w:2}]->(b),(a)-[:S {w:3}]->(b)",
    "MATCH (a:N {id:2}),(b:N {id:3}) CREATE (a)-[:R {w:4}]->(b),(b)-[:S {w:5}]->(a)",
]

MUST_RESOLVE = {
    "distinct_edge": "MATCH (a:N)<-[r:R]-(b:N) RETURN count(DISTINCT r)",
    "group_by_edge": "MATCH (a:N)<-[r:R]-(b:N) WITH r, count(*) AS c RETURN sum(c)",
    # WHERE id(r) = id(s) over this cross product aborts on develop as well
    # (project_join_condition_optimizer.cpp: "Fail to get probe type").
    "edge_equality": "MATCH (a:N)<-[r:R]-(b:N), (c:N)-[s:S]->(d:N) RETURN sum(CASE WHEN r = s THEN 1 ELSE 0 END)",
    "edge_id_equality": "MATCH (a:N)<-[r:R]-(b:N), (c:N)-[s:S]->(d:N) RETURN sum(CASE WHEN id(r) = id(s) THEN 1 ELSE 0 END)",
    "edge_inequality": "MATCH (a:N)<-[r:R]-(b:N) WITH r MATCH (c:N)-[s:S]->(d:N) WHERE r <> s RETURN count(*)",
    "join_on_edge": "MATCH (a:N)<-[r:R]-(b:N) WITH r MATCH (x:N)-[r]->(y:N) RETURN count(*)",
    "edge_value_join": "MATCH (a:N)<-[r:R]-(b:N) WITH r, a MATCH (a)<-[s:S]-(x:N) WITH r, s WHERE r = s RETURN count(*)",
    "id_of_edge": "MATCH (a:N)<-[r:R]-(b:N) RETURN id(r)",
    "return_edge": "MATCH (a:N)<-[r:R]-(b:N) RETURN r",
    "collect_edge": "MATCH (a:N)<-[r:R]-(b:N) WITH collect(r) AS rs UNWIND rs AS x RETURN count(x)",
    "unwind_relationships": "MATCH p = (a:N)<-[:R]-(b:N) UNWIND relationships(p) AS x RETURN count(x)",
    "nodes_of_path": "MATCH p = (a:N)<-[:R]-(b:N) RETURN size(nodes(p))",
    "return_path": "MATCH p = (a:N)<-[:R]-(b:N) RETURN p",
    "unused_path": "MATCH p = (a:N)<-[:R]-(b:N) RETURN count(*)",
    "exists_subquery": "MATCH (a:N) WHERE EXISTS { MATCH (a)<-[r:R]-(b:N) WHERE r.w > 0 } RETURN count(*)",
    "count_subquery": "MATCH (a:N) RETURN sum(COUNT { MATCH (a)<-[r:R]-(b:N) })",
    "variable_length": "MATCH (a:N)<-[:R*1..2]-(b:N) RETURN count(*)",
}
WRITES = {
    "delete_edge": "MATCH (a:N {id:2})<-[r:R]-(b:N) DELETE r",
    "set_edge": "MATCH (a:N {id:2})<-[r:R]-(b:N) SET r.w = r.w + 10",
    "merge_after_match": "MATCH (a:N {id:3})<-[r:R]-(b:N) MERGE (b)-[:S {w:9}]->(a)",
    "create_after_match": "MATCH (a:N {id:3})<-[r:R]-(b:N) CREATE (b)-[:S {w:9}]->(a)",
}
MUST_ELIDE = {
    # Same-label expands: NeuG matches under homomorphism (see the pin below).
    "repeated_label": "MATCH (a:N)<-[r1:R]-(b:N)<-[r2:R]-(c:N) RETURN count(*)",
    "property_count": "MATCH (a:N)<-[r:R]-(b:N) RETURN b.id, count(*), sum(r.w) ORDER BY b.id",
    "endpoint_rows": "MATCH (a:N)<-[r:R]-(b:N) RETURN a.id, b.id, r.w ORDER BY a.id, b.id, r.w",
    # COUNT(r) only tests r for null, including OPTIONAL null extension.
    "count_edge": "MATCH (a:N) OPTIONAL MATCH (a)<-[r:R]-(b:N) RETURN a.id, count(r) ORDER BY a.id",
}

CHILD = textwrap.dedent(r"""
    import gc, json, os, sys, tempfile
    from neug.database import Database
    setup, cases = json.loads(sys.argv[1]), json.loads(sys.argv[2])
    out = {}
    with tempfile.TemporaryDirectory(prefix="elision-") as path:
        db = Database(db_path=path, mode="w", max_thread_num=1, checkpoint_on_close=False)
        c = db.connect()
        for q in setup:
            list(c.execute(q))
        for name, q in cases:
            print(f"CASE_BEGIN {name}", file=sys.stderr, flush=True)
            try:
                out[name] = sorted(list(map(str, row)) for row in c.execute(f"// case {name}\n{q}"))
            except Exception as error:
                out[name] = "ERROR " + str(error)[-200:]
            print(f"CASE_END {name}", file=sys.stderr, flush=True)
        c.close(); db._connections.clear(); c = None; gc.collect(); db.close()
    print("RESULT " + json.dumps(out))
""")


def run(cases, elide=True):
    env = {k: v for k, v in os.environ.items() if not k.startswith("NEUG_")}
    env.update(DEBUG="ON", NEUG_LOG_EDGE_IDENTITY_ELISION="1", NEUG_DISABLE_INDEX_REWRITE="1")
    if not elide:
        env["NEUG_DISABLE_EDGE_IDENTITY_ELISION"] = "1"
    done = subprocess.run([sys.executable, "-c", CHILD, json.dumps(SETUP), json.dumps(list(cases.items()))],
                          env=env, capture_output=True, text=True, timeout=600)
    result = next(line for line in done.stdout.splitlines() if line.startswith("RESULT "))
    decisions, current = {}, None
    for line in done.stderr.splitlines():
        if line.startswith("CASE_BEGIN "):
            current = line.split()[1]
        elif line.startswith("CASE_END "):
            current = None
        elif current and "EDGE_IDENTITY_ELISION elided=" in line:
            decisions.setdefault(current, []).append(line.split("EDGE_IDENTITY_ELISION ", 1)[1])
    return json.loads(result[len("RESULT "):]), decisions


class EdgeIdentityElisionTest(unittest.TestCase):
    def check(self, cases, expect_elide):
        rows_on, decisions = run(cases, elide=True)
        rows_off, _ = run(cases, elide=False)
        for name in cases:
            if name not in decisions and not expect_elide:
                # Rejected before physical planning: nothing executed.
                self.assertTrue(str(rows_on[name]).startswith("ERROR"), f"{name}: no decision logged")
                print(f"  {name}: not compiled ({str(rows_on[name])[:90]})", file=sys.stderr)
                continue
            self.assertIn(name, decisions, f"{name}: no compilation decision logged")
            elided = [d for d in decisions[name] if d.startswith("elided=1")]
            if expect_elide:
                self.assertTrue(elided, f"{name}: expected elision, got {decisions[name]}")
            else:
                self.assertFalse(elided, f"{name}: must resolve, got {elided}")
            self.assertEqual(rows_on[name], rows_off[name], name)

    def test_observing_plans_resolve(self):
        self.check(MUST_RESOLVE, expect_elide=False)

    def test_writes_after_match_resolve(self):
        for name, query in WRITES.items():  # one fresh graph per write
            self.check({name: query}, expect_elide=False)

    def test_property_only_plans_elide(self):
        self.check(MUST_ELIDE, expect_elide=True)


class HomomorphicMatchingPin(unittest.TestCase):
    """The elision analysis lets expands of one relationship label elide
    because NeuG never checks relationship uniqueness."""

    def test_relationship_uniqueness_semantics_unchanged(self):
        cases = {
            "cross_product": "MATCH (a:N)-[r1:R]->(b:N), (c:N)-[r2:R]->(d:N) RETURN count(*)",
            "shared_endpoint": "MATCH (a:N)-[r1:R]->(b:N)<-[r2:R]-(c:N) RETURN count(*)",
        }
        rows, _ = run(cases)
        message = ("relationship uniqueness semantics changed: restore the repeated-label "
                   "resolve rule in the elision analysis (gopt_planner.cc)")
        # Three R edges (two parallel 1->2, one 2->3): homomorphism counts
        # 3 * 3 = 9 and 2 * 2 + 1 = 5; isomorphism would give 6 and 2.
        self.assertEqual(rows["cross_product"], [["9"]], message)
        self.assertEqual(rows["shared_endpoint"], [["5"]], message)


if __name__ == "__main__":
    unittest.main()
