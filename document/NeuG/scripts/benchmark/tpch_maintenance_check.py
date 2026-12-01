#!/usr/bin/env python3
"""Incremental-maintenance check for the TPC-H FILL index kinds on a small database.

    python3 tpch_maintenance_check.py <copy of a TPC-H SF0.01 NeuG database>

Builds seven representative TPC-H indexes (A1, A2, A3, A6, A7, A12, A13 with
fixed parameters), deletes and re-inserts L_ORDER, L_PS, O_CUST, PS_SUPP and
L_PART edges through Cypher (which triggers FILL maintenance), and after every
step compares each stored value with a fresh recomputation of the FILL source
(rewrite disabled). After the deletes and at the end it also runs the matching
aggregate stages with rewriting off and on and compares them. Prints
RESULT PASS/FAIL. Changes are not checkpointed; use a disposable copy.
NeuG runtime: NEUG_ROOT (default: PathFold/ of this repository), NEUG_BUILD_DIR (default /build).
"""
import os
import subprocess
import sys

if os.environ.get("TPCH_MAINT_CHILD") != "1":
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from run_tpch import runtime_env
    env = runtime_env()
    env["TPCH_MAINT_CHILD"] = "1"
    sys.exit(subprocess.call([sys.executable, os.path.abspath(__file__)] + sys.argv[1:], env=env))

import math
os.environ["NEUG_DISABLE_INDEX_REWRITE"] = "1"   # ground truth must not read indexes
import neug

DB = sys.argv[1]
WIN = ("1994-01-01", "1995-01-01")
INDEXES = {
    # name: (DDL statements, actual query, expected query)
    "A1 Orders.tpchLateCnt (DATE col<col, COUNT)": (
        ["ALTER TABLE Orders ADD IF NOT EXISTS tpchLateCnt INT64 DEFAULT 0",
         "FILL Orders(tpchLateCnt) FROM (MATCH (l:Lineitem)-[:L_ORDER]->(o:Orders) "
         "WHERE l.commitdate < l.receiptdate RETURN o.id, count(*))"],
        "MATCH (o:Orders) WHERE o.tpchLateCnt <> 0 RETURN o.id, o.tpchLateCnt",
        "MATCH (l:Lineitem)-[:L_ORDER]->(o:Orders) WHERE l.commitdate < l.receiptdate RETURN o.id, count(*)"),
    "A3 Customer.tpchOrderCntFiltered (NOT CONTAINS, COUNT)": (
        ["ALTER TABLE Customer ADD IF NOT EXISTS tpchOrderCntFiltered INT64 DEFAULT 0",
         "FILL Customer(tpchOrderCntFiltered) FROM (MATCH (o:Orders)-[:O_CUST]->(c:Customer) "
         "WHERE NOT o.comment CONTAINS 'special.*requests' RETURN c.id, count(*))"],
        "MATCH (c:Customer) WHERE c.tpchOrderCntFiltered <> 0 RETURN c.id, c.tpchOrderCntFiltered",
        "MATCH (o:Orders)-[:O_CUST]->(c:Customer) WHERE NOT o.comment CONTAINS 'special.*requests' "
        "RETURN c.id, count(*)"),
    "A7 Nation.tpchStockValue (SUM with cast)": (
        ["ALTER TABLE Nation ADD IF NOT EXISTS tpchStockValue DOUBLE DEFAULT 0.0",
         "FILL Nation(tpchStockValue) FROM (MATCH (ps:PartSupp)-[:PS_SUPP]->(:Supplier)-[:S_NATION]->(n:Nation) "
         "RETURN n.id, sum(ps.supplycost * ps.availqty))"],
        "MATCH (n:Nation) WHERE n.tpchStockValue <> 0.0 RETURN n.id, n.tpchStockValue",
        "MATCH (ps:PartSupp)-[:PS_SUPP]->(:Supplier)-[:S_NATION]->(n:Nation) "
        "RETURN n.id, sum(ps.supplycost * ps.availqty)"),
    "A6 PartSupp.tpchShipQty (SUM, CAST date window)": (
        ["ALTER TABLE PartSupp ADD IF NOT EXISTS tpchShipQty DOUBLE DEFAULT 0.0",
         f"FILL PartSupp(tpchShipQty) FROM (MATCH (l:Lineitem)-[:L_PS]->(ps:PartSupp) "
         f"WHERE l.shipdate >= CAST('{WIN[0]}' AS DATE) AND l.shipdate < CAST('{WIN[1]}' AS DATE) "
         f"RETURN ps.id, sum(l.quantity))"],
        "MATCH (ps:PartSupp) WHERE ps.tpchShipQty <> 0.0 RETURN ps.id, ps.tpchShipQty",
        f"MATCH (l:Lineitem)-[:L_PS]->(ps:PartSupp) WHERE l.shipdate >= CAST('{WIN[0]}' AS DATE) "
        f"AND l.shipdate < CAST('{WIN[1]}' AS DATE) RETURN ps.id, sum(l.quantity)"),
    "A2 Orders.tpchRetRevenue/RetCnt (SUM+COUNT)": (
        ["ALTER TABLE Orders ADD IF NOT EXISTS tpchRetRevenue DOUBLE DEFAULT 0.0",
         "ALTER TABLE Orders ADD IF NOT EXISTS tpchRetCnt INT64 DEFAULT 0",
         "FILL Orders(tpchRetRevenue, tpchRetCnt) FROM (MATCH (l:Lineitem)-[:L_ORDER]->(o:Orders) "
         "WHERE l.returnflag = 'R' RETURN o.id, sum(l.extendedprice * (1.0 - l.discount)), count(*))"],
        "MATCH (o:Orders) WHERE o.tpchRetCnt <> 0 RETURN o.id, o.tpchRetRevenue, o.tpchRetCnt",
        "MATCH (l:Lineitem)-[:L_ORDER]->(o:Orders) WHERE l.returnflag = 'R' "
        "RETURN o.id, sum(l.extendedprice * (1.0 - l.discount)), count(*)"),
    "A12 Orders.tpchQ12Mode1 (mode + DATE cols + CAST window, COUNT)": (
        ["ALTER TABLE Orders ADD IF NOT EXISTS tpchQ12Mode1 INT64 DEFAULT 0",
         "FILL Orders(tpchQ12Mode1) FROM (MATCH (l:Lineitem)-[:L_ORDER]->(o:Orders) "
         "WHERE l.shipmode = 'MAIL' AND l.commitdate < l.receiptdate AND l.shipdate < l.commitdate AND l.receiptdate >= CAST('1994-01-01' AS DATE) AND l.receiptdate < CAST('1995-01-01' AS DATE) RETURN o.id, count(*))"],
        "MATCH (o:Orders) WHERE o.tpchQ12Mode1 <> 0 RETURN o.id, o.tpchQ12Mode1",
        "MATCH (l:Lineitem)-[:L_ORDER]->(o:Orders) WHERE l.shipmode = 'MAIL' AND l.commitdate < l.receiptdate AND l.shipdate < l.commitdate AND l.receiptdate >= CAST('1994-01-01' AS DATE) AND l.receiptdate < CAST('1995-01-01' AS DATE) RETURN o.id, count(*)"),
    "A13 Part.tpchQ19Rev1 (OR + quantity window, SUM)": (
        ["ALTER TABLE Part ADD IF NOT EXISTS tpchQ19Rev1 DOUBLE DEFAULT 0.0",
         "FILL Part(tpchQ19Rev1) FROM (MATCH (l:Lineitem)-[:L_PART]->(p:Part) "
         "WHERE (l.shipmode = 'AIR' OR l.shipmode = 'AIR REG') AND l.shipinstruct = 'DELIVER IN PERSON' AND l.quantity >= CAST(1 AS DOUBLE) AND l.quantity <= CAST(1 AS DOUBLE) + 10.0 RETURN p.id, sum(l.extendedprice * (1.0 - l.discount)))"],
        "MATCH (p:Part) WHERE p.tpchQ19Rev1 <> 0.0 RETURN p.id, p.tpchQ19Rev1",
        "MATCH (l:Lineitem)-[:L_PART]->(p:Part) WHERE (l.shipmode = 'AIR' OR l.shipmode = 'AIR REG') AND l.shipinstruct = 'DELIVER IN PERSON' AND l.quantity >= CAST(1 AS DOUBLE) AND l.quantity <= CAST(1 AS DOUBLE) + 10.0 "
        "RETURN p.id, sum(l.extendedprice * (1.0 - l.discount))"),
}


def rows(c, q, mode="read"):
    return [list(r) for r in c.execute(q, access_mode=mode)]


def as_map(rs):
    return {r[0]: tuple(r[1:]) for r in rs}


def same(a, b):
    if a.keys() != b.keys():
        return False, f"keys differ: only-stored={sorted(set(a) - set(b))[:5]} only-expected={sorted(set(b) - set(a))[:5]}"
    for k in a:
        for x, y in zip(a[k], b[k]):
            if not math.isclose(float(x), float(y), rel_tol=1e-9, abs_tol=1e-6):
                return False, f"value differs at {k}: stored={a[k]} expected={b[k]}"
    return True, f"{len(a)} keys"


def check(c, step):
    ok_all = True
    for name, (_, actual, expected) in INDEXES.items():
        ok, msg = same(as_map(rows(c, actual)), as_map(rows(c, expected)))
        ok_all &= ok
        print(f"  [{step}] {'OK  ' if ok else 'FAIL'} {name}: {msg}", flush=True)
    return ok_all


PROBES = [l.split("|||") for l in """a2-stage|||MATCH (o:Orders)<-[:L_ORDER]-(l:Lineitem) WHERE l.returnflag = 'R' WITH o, sum(l.extendedprice * (1.0 - l.discount)) AS r RETURN count(*) AS groups, sum(r) AS total
a1-stage|||MATCH (o:Orders)<-[:L_ORDER]-(l:Lineitem) WHERE l.commitdate < l.receiptdate WITH o, count(*) AS n RETURN count(*) AS groups, sum(n) AS total
a6-stage|||MATCH (ps:PartSupp)<-[:L_PS]-(l:Lineitem) WHERE l.shipdate >= CAST('1994-01-01' AS DATE) AND l.shipdate < CAST('1995-01-01' AS DATE) WITH ps, sum(l.quantity) AS q RETURN count(*) AS groups, sum(q) AS total
a3-optional|||MATCH (c:Customer) OPTIONAL MATCH (c)<-[:O_CUST]-(o:Orders) WHERE NOT o.comment CONTAINS 'special.*requests' WITH c, count(o) AS c_count RETURN c_count, count(*) AS custdist ORDER BY custdist DESC, c_count DESC
a12-stage|||MATCH (o:Orders)<-[:L_ORDER]-(l:Lineitem) WHERE l.shipmode = 'MAIL' AND l.commitdate < l.receiptdate AND l.shipdate < l.commitdate AND l.receiptdate >= CAST('1994-01-01' AS DATE) AND l.receiptdate < CAST('1995-01-01' AS DATE) WITH o, count(*) AS n RETURN count(*) AS groups, sum(n) AS total
a13-stage|||MATCH (l:Lineitem)-[:L_PART]->(p:Part) WHERE p.brand = 'Brand#12' AND (l.shipmode = 'AIR' OR l.shipmode = 'AIR REG') AND l.shipinstruct = 'DELIVER IN PERSON' AND l.quantity >= CAST(1 AS DOUBLE) AND l.quantity <= CAST(1 AS DOUBLE) + 10.0 WITH p, sum(l.extendedprice * (1.0 - l.discount)) AS r RETURN count(*) AS groups, sum(r) AS total
a7-stage|||MATCH (ps:PartSupp)-[:PS_SUPP]->(:Supplier)-[:S_NATION]->(n:Nation) WHERE n.name = 'ALGERIA' WITH n, sum(ps.supplycost * ps.availqty) AS stock RETURN stock""".splitlines()]
SERIAL = [0]


def probe(c, step):
    ok_all = True
    for name, q in PROBES:
        out = {}
        for flag in ("1", "0"):
            SERIAL[0] += 1
            os.environ["NEUG_DISABLE_INDEX_REWRITE"] = flag
            print(f"=====BEGIN {step}:{name}:{flag}=====", file=sys.stderr, flush=True)
            out[flag] = rows(c, f"// probe {SERIAL[0]}\n" + q)
            print(f"=====END {step}:{name}:{flag}=====", file=sys.stderr, flush=True)
        os.environ["NEUG_DISABLE_INDEX_REWRITE"] = "1"
        same_rows = len(out["1"]) == len(out["0"]) and all(
            len(a) == len(b) and all(math.isclose(float(x), float(y), rel_tol=1e-9, abs_tol=1e-6)
                                     for x, y in zip(a, b)) for a, b in zip(out["1"], out["0"]))
        ok_all &= same_rows
        print(f"  [{step}] {'OK  ' if same_rows else 'FAIL'} rewrite on/off {name}: off={out['1'][:2]} on={out['0'][:2]}", flush=True)
    return ok_all


def main():
    db = neug.Database(DB, mode="w", max_thread_num=1, checkpoint_on_close=False)
    c = db.connect()
    for name, (ddl, _, _) in INDEXES.items():
        for st in ddl:
            list(c.execute(st, access_mode="update"))
    ok = check(c, "built")

    # Edges to remove: late lineitems (A1), returned lineitems (A2), lineitems in the window (A6),
    # orders with/without the comment pattern (A3), partsupps of nation-0 suppliers (A7).
    li_late = rows(c, "MATCH (l:Lineitem)-[:L_ORDER]->(o:Orders) WHERE l.commitdate < l.receiptdate "
                      "RETURN l.id, o.id ORDER BY l.id LIMIT 40")
    li_ret = rows(c, "MATCH (l:Lineitem)-[:L_ORDER]->(o:Orders) WHERE l.returnflag = 'R' "
                     "RETURN l.id, o.id ORDER BY l.id DESC LIMIT 40")
    # remove every lineitem of a few orders so their keys must lose presence
    whole = rows(c, "MATCH (l:Lineitem)-[:L_ORDER]->(o:Orders) WHERE o.id IN [1, 2, 3, 4, 5] RETURN l.id, o.id")
    li_ps = rows(c, f"MATCH (l:Lineitem)-[:L_PS]->(ps:PartSupp) WHERE l.shipdate >= CAST('{WIN[0]}' AS DATE) "
                    f"AND l.shipdate < CAST('{WIN[1]}' AS DATE) RETURN l.id, ps.id ORDER BY l.id LIMIT 40")
    o_cust = rows(c, "MATCH (o:Orders)-[:O_CUST]->(c:Customer) RETURN o.id, c.id ORDER BY o.id LIMIT 60")
    o_cust += rows(c, "MATCH (o:Orders)-[:O_CUST]->(c:Customer) WHERE o.comment CONTAINS 'special.*requests' "
                      "RETURN o.id, c.id LIMIT 10")
    ps_s = rows(c, "MATCH (ps:PartSupp)-[:PS_SUPP]->(s:Supplier)-[:S_NATION]->(n:Nation) WHERE n.id = 0 "
                   "RETURN ps.id, s.id LIMIT 40")
    li_q12 = rows(c, "MATCH (l:Lineitem)-[:L_ORDER]->(o:Orders) WHERE l.shipmode = 'MAIL' AND l.commitdate < l.receiptdate AND l.shipdate < l.commitdate AND l.receiptdate >= CAST('1994-01-01' AS DATE) AND l.receiptdate < CAST('1995-01-01' AS DATE) RETURN l.id, o.id LIMIT 40")
    li_q19 = rows(c, "MATCH (l:Lineitem)-[:L_PART]->(p:Part) WHERE (l.shipmode = 'AIR' OR l.shipmode = 'AIR REG') AND l.shipinstruct = 'DELIVER IN PERSON' AND l.quantity >= CAST(1 AS DOUBLE) AND l.quantity <= CAST(1 AS DOUBLE) + 10.0 RETURN l.id, p.id LIMIT 40")
    l_order = {tuple(x) for x in li_late + li_ret + whole + li_q12}
    plan = [("L_ORDER", "Lineitem", "Orders", sorted(l_order)),
            ("L_PS", "Lineitem", "PartSupp", sorted({tuple(x) for x in li_ps})),
            ("O_CUST", "Orders", "Customer", sorted({tuple(x) for x in o_cust})),
            ("PS_SUPP", "PartSupp", "Supplier", sorted({tuple(x) for x in ps_s})),
            ("L_PART", "Lineitem", "Part", sorted({tuple(x) for x in li_q19}))]

    for rel, src, dst, pairs in plan:
        for a, b in pairs:
            list(c.execute(f"MATCH (a:{src})-[e:{rel}]->(b:{dst}) WHERE a.id = {a} AND b.id = {b} DELETE e",
                           access_mode="update"))
        print(f"deleted {len(pairs)} {rel} edges", flush=True)
        ok &= check(c, f"after delete {rel}")
    ok &= probe(c, "after deletes")
    for rel, src, dst, pairs in plan:
        back = pairs[::2]
        for a, b in back:
            list(c.execute(f"MATCH (a:{src}), (b:{dst}) WHERE a.id = {a} AND b.id = {b} "
                           f"CREATE (a)-[:{rel}]->(b)", access_mode="update"))
        print(f"re-inserted {len(back)} {rel} edges", flush=True)
        ok &= check(c, f"after insert {rel}")
    ok &= probe(c, "final")
    c.close(); db.close()
    print("RESULT", "PASS" if ok else "FAIL")


main()
