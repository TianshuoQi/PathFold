#!/usr/bin/env python3
"""Build TPC-H materializations for the manual Neo4j/Kuzu rewrites.

Most source expressions are the NeuG FILL definitions. Neo4j reads its build
definitions under Neo4j/queries/index/tpch. The queries whose optimized text
CICO generated build their indexes with CICO's own statements instead
({Neo4j,Kuzu}/queries/index/tpch/q*/cico.cypher once, cico-parameter.cypher
per parameter group). Run static once on a fresh optimized database, then
parameter once before each group's measurements.
The historical Q5 scalar can be selected explicitly for reproducing old runs.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import csv
import hashlib
import json
import math
from pathlib import Path
import re
import time

REPO = Path(__file__).resolve().parents[4]
INDEX = REPO / "NeuG/queries/index/tpch"
NEO_TARGET_INDEX = REPO / "Neo4j/queries/index/tpch"
NEO_STATIC_ORDER = (
    (2, "fill:Supplier.tpchNationR,Supplier.tpchRegion"),
    (4, "fill:Orders.tpchLateCnt"),
    (5, "fill:TPCH_Q5_LOCAL_REV"),
    (7, "fill:Orders.tpchCustNation"),
    (8, "fill:Orders.tpchCustRegion"),
    (18, "fill:Orders.tpchQtySum"),
)
NEO_PARAMETER_NAMES = {
    12: ("clear:Orders.tpchQ12Mode1", "q12:Orders.tpchQ12Mode1",
         "clear:Orders.tpchQ12Mode2", "q12:Orders.tpchQ12Mode2"),
    13: ("clear:Customer.tpchOrderCntFiltered", "q13:Customer.tpchOrderCntFiltered"),
}
# Queries whose optimized text CICO generated, with the index columns their CICO
# build statements write. Their manual builds are replaced by the CICO statements.
CICO_STATIC = {"neo4j": (10, 11), "kuzu": (2, 10, 11, 18)}
CICO_PARAMETER = {"neo4j": (3, 14, 15, 19, 20), "kuzu": (3, 14, 15, 19, 20)}
CICO_COLUMNS = {
    2: {"Supplier.tpchNationR", "Supplier.tpchRegion"}, 3: {"Orders.tpchRevShippedAfter"},
    10: {"Orders.tpchRetRevenue", "Orders.tpchRetCnt"}, 11: {"Nation.tpchStockValue"},
    14: {"Part.tpchMonthRev"}, 15: {"Supplier.tpchQuarterRev"}, 18: {"Orders.tpchQtySum"},
    19: {"Part.tpchQ19Rev1", "Part.tpchQ19Rev2", "Part.tpchQ19Rev3"}, 20: {"PartSupp.tpchShipQty"},
}
CICO_DIR = {"neo4j": REPO / "Neo4j/queries/index/tpch", "kuzu": REPO / "Kuzu/queries/index/tpch"}
STATIC_INDEX = REPO / "experiments/exp-1/part1/scripts/tpch_manual_static.cypher"
NEO_RANGE_INDEXES = NEO_TARGET_INDEX / "range-indexes.cypher"
Q5_REL_INDEX = INDEX / "q5/index.cypher"
PARAMETER_KEYS = {
    3: ["date"], 12: ["shipmode1", "date", "dateEnd", "shipmode2", "date", "dateEnd"],
    13: ["commentCore"], 14: ["date", "dateEnd"], 15: ["date", "dateEnd"],
    19: ["quantity1", "quantity1", "quantity2", "quantity2", "quantity3", "quantity3"],
    20: ["date", "dateEnd"],
}


def statements(path: Path) -> list[str]:
    lines = [line for line in path.read_text().splitlines() if not line.lstrip().startswith("//")]
    return [item.strip() for item in "\n".join(lines).split(";") if item.strip()]


def split_exprs(text: str) -> list[str]:
    pieces, depth, start = [], 0, 0
    for i, char in enumerate(text):
        if char == "(": depth += 1
        elif char == ")": depth -= 1
        elif char == "," and depth == 0:
            pieces.append(text[start:i].strip()); start = i + 1
    pieces.append(text[start:].strip())
    return pieces


def parameter_rows(sf: int, sample: int) -> dict[int, dict]:
    path = REPO / f"parameters/tpch-sf{sf}/experiment-benchmark.csv"
    rows = {}
    with path.open(newline="") as handle:
        for row in csv.DictReader(handle, delimiter="|"):
            if int(row["sample_index"]) == sample:
                q = int(row["query"].split("-")[1])
                if q in rows: raise ValueError(f"duplicate parameter row: q{q}/sample{sample}")
                rows[q] = json.loads(row["parameters"])
    if set(rows) != set(range(1, 23)):
        raise ValueError(f"{path}: sample {sample} must contain exactly Q1..Q22")
    return rows


def render_parameter_file(q: int, params: dict) -> list[str]:
    text = (INDEX / f"q{q}/parameter.cypher").read_text()
    keys = PARAMETER_KEYS[q]
    if text.count("{}") != len(keys):
        raise ValueError(f"q{q}: parameter template changed")
    for key in keys:
        text = text.replace("{}", str(params[key]), 1)
    return [item.strip() for item in "\n".join(line for line in text.splitlines()
            if not line.lstrip().startswith("//")).split(";") if item.strip()]


def dialect(text: str, system: str) -> str:
    if system == "neo4j":
        text = re.sub(r"CAST\(([^()]+?) AS DATE\)", r"date(\1)", text)
        text = re.sub(r"CAST\(([^()]+?) AS DOUBLE\)", r"toFloat(\1)", text)
        text = re.sub(r"NOT (\w+\.comment) CONTAINS '([^']+)'",
                      lambda m: f"NOT ({m[1]} =~ '.*{m[2]}.*')", text)
    else:
        text = re.sub(r"NOT (\w+\.comment) CONTAINS '([^']+)'",
                      lambda m: f"NOT ({m[1]} =~ '.*{m[2]}.*')", text)
    return text


def fill_to_set(statement: str, system: str) -> tuple[str, list[str]]:
    match = re.fullmatch(r"FILL\s+(\w+)\s*\(([^)]*)\)\s+FROM\s*\((.*)\)", statement, re.S)
    if not match:
        raise ValueError(f"cannot translate FILL: {statement[:100]}")
    table, columns, source = match.groups()
    columns = [c.strip() for c in columns.split(",")]
    body, returned = source.rsplit("RETURN", 1)
    expressions = split_exprs(returned)
    key = re.fullmatch(r"(\w+)\.id", expressions[0])
    if not key or len(expressions) != len(columns) + 1:
        raise ValueError(f"unexpected FILL return list: {statement[:100]}")
    variable = key[1]
    projections = ", ".join(f"{expression} AS value{i}" for i, expression in enumerate(expressions[1:]))
    assignments = ", ".join(f"{variable}.{column} = value{i}" for i, column in enumerate(columns))
    cypher = f"{body.strip()}\nWITH {variable}, {projections}\nSET {assignments}\nRETURN count(*)"
    return dialect(cypher, system), [f"{table}.{column}" for column in columns]


def q5_relation_steps(system: str) -> list[tuple[str, str]]:
    """Translate NeuG's order/supplier-nation A8 into the same derived relation."""
    if system == "neo4j":
        dedicated = statements(NEO_TARGET_INDEX / "q5/index.cypher")
        if len(dedicated) != 1:
            raise ValueError("Neo4j Q5 requires one relation build")
        return [("fill:TPCH_Q5_LOCAL_REV", dedicated[0])]
    schema, fill = statements(Q5_REL_INDEX)
    shared = statements(INDEX / "index.cypher")
    if schema not in shared or fill not in shared:
        raise ValueError("Q5 relation definition differs from the shared NeuG FILL set")
    relation = "TPCH_Q5_LOCAL_REV"
    if not re.fullmatch(
            rf"CREATE REL TABLE IF NOT EXISTS {relation}\s*\(\s*FROM Orders TO Nation,\s*revenue DOUBLE DEFAULT 0\.0\s*\)",
            schema, re.S):
        raise ValueError(f"unexpected Q5 relation schema: {schema}")
    match = re.fullmatch(rf"FILL {relation}\(\) FROM \((.*)\)", fill, re.S)
    if not match:
        raise ValueError(f"unexpected Q5 relation FILL: {fill[:100]}")
    body, returned = match[1].rsplit("RETURN", 1)
    outputs = split_exprs(returned)
    if outputs[:2] != ["o.id", "n.id"] or len(outputs) != 3:
        raise ValueError(f"unexpected Q5 relation keys: {returned}")
    aggregate = re.fullmatch(r"(sum\(.*\)) AS revenue", outputs[2], re.S)
    if not aggregate:
        raise ValueError(f"unexpected Q5 relation value: {returned}")
    source = body.strip()
    if system == "kuzu":
        query = (f"{source}\nWITH o, n, {aggregate[1]} AS revenue\n"
                 f"CREATE (o)-[:{relation} {{revenue: revenue}}]->(n)\nRETURN count(*)")
        return [("schema:TPCH_Q5_LOCAL_REV", schema),
                ("fill:TPCH_Q5_LOCAL_REV", query)]
    raise ValueError(f"unsupported system: {system}")


def q5_legacy_cleanup_steps(system: str) -> list[tuple[str, str]]:
    """Remove the old scalar only after the replacement relation is built."""
    if system == "kuzu":
        return [("drop:Orders.tpchLocalRev", "ALTER TABLE Orders DROP IF EXISTS tpchLocalRev")]
    if system == "neo4j":
        return [
            ("drop-index:Orders.tpchLocalRev", "DROP INDEX tpch_orders_tpchlocalrev IF EXISTS"),
            ("drop:Orders.tpchLocalRev",
             "MATCH (o:Orders) WHERE o.tpchLocalRev IS NOT NULL\n"
             "CALL (o) { REMOVE o.tpchLocalRev } IN TRANSACTIONS OF 10000 ROWS\n"
             "RETURN count(*)"),
        ]
    raise ValueError(f"unsupported system: {system}")


def neo4j_q20_fill(params: dict) -> str:
    """Refresh the PartSupp rows selected by this Q20 parameter group."""
    color, nation = params["color"], params["nation"]
    start, end = params["date"], params["dateEnd"]
    if not re.fullmatch(r"[a-z]+", color) or not re.fullmatch(r"[A-Z ]+", nation):
        raise ValueError("unexpected Q20 color or nation")
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", start) or not re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}", end):
        raise ValueError("unexpected Q20 date range")
    return ("MATCH (n:Nation) USING SCAN n:Nation\n"
            f"WHERE n.name = '{nation}'\n"
            "MATCH (n)<-[:S_NATION]-(s:Supplier)<-[:PS_SUPP]-(ps:PartSupp)-[:PS_PART]->(p:Part)\n"
            f"WHERE p.name STARTS WITH '{color}'\n"
            "OPTIONAL MATCH (l:Lineitem)-[:L_PS]->(ps)\n"
            f"WHERE l.shipdate >= date('{start}') AND l.shipdate < date('{end}')\n"
            "WITH ps, sum(l.quantity) AS qty\n"
            "SET ps.tpchShipQty = coalesce(qty, 0.0)\nRETURN count(*)")


def neo4j_target_steps(query: int, params: dict | None = None) -> list[tuple[str, str]]:
    """Read the Neo4j Q15/Q18/Q19 build statements used at execution time."""
    if query not in (15, 18, 19):
        raise ValueError(query)
    path = NEO_TARGET_INDEX / f"q{query}" / ("index.cypher" if query == 18 else "parameter.cypher")
    templates = statements(path)
    if query == 18:
        if len(templates) != 1:
            raise ValueError("Q18 requires one shared static build")
        return [("fill:Orders.tpchQtySum", templates[0])]
    if params is None:
        raise ValueError(f"Q{query} requires parameters")
    if query == 15:
        values = {key: params[key] for key in ("date", "dateEnd")}
        if any(not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value)
               for value in values.values()):
            raise ValueError("invalid Q15 date range")
        names = ("clear:Supplier.tpchQuarterRev", "q15:Supplier.tpchQuarterRev")
    else:
        values = {f"quantity{i}": params[f"quantity{i}"] for i in (1, 2, 3)}
        if any(isinstance(value, bool) or not isinstance(value, (int, float))
               or not math.isfinite(value) for value in values.values()):
            raise ValueError("invalid Q19 quantities")
        targets = ",".join(f"Part.tpchQ19Rev{i}" for i in (1, 2, 3))
        names = (f"clear:{targets}", f"q19:{targets}")
    if len(templates) != 2:
        raise ValueError(f"Q{query} requires clear and fill statements")
    return list(zip(names, [template.format(**values) for template in templates]))


def neo4j_file_plan(phase: str, params: dict[int, dict] | None,
                    query: int | None) -> list[tuple[str, str]]:
    """Neo4j optimized setup uses only its own 15 query definition pairs."""
    if phase == "static":
        result = []
        for q, name in NEO_STATIC_ORDER:
            sql = statements(NEO_TARGET_INDEX / f"q{q}/index.cypher")
            if len(sql) != 1:
                raise ValueError(f"Q{q} requires one shared static statement")
            result.append((name, sql[0]))
        # Range indexes on the index properties (Q7, Q12), after the static build.
        for statement in statements(NEO_RANGE_INDEXES):
            result.append(("range-index:" + statement.split()[3] if statement.startswith("CREATE") else "range-index:await", statement))
        return result
    if params is None:
        raise ValueError("Neo4j parameter setup needs parameters")
    result = []
    for q, names in NEO_PARAMETER_NAMES.items():
        if query is not None and q != query:
            continue
        values = params[q]
        for key in ("date", "dateEnd"):
            if key in values and (not isinstance(values[key], str) or
                                  not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", values[key])):
                raise ValueError(f"Q{q}: invalid {key}")
        for key in ("shipmode1", "shipmode2", "nation"):
            if key in values and (not isinstance(values[key], str) or
                                  not re.fullmatch(r"[A-Z ]+", values[key])):
                raise ValueError(f"Q{q}: invalid {key}")
        if "color" in values and (not isinstance(values["color"], str) or
                                   not re.fullmatch(r"[a-z]+", values["color"])):
            raise ValueError(f"Q{q}: invalid color")
        if "commentCore" in values and (not isinstance(values["commentCore"], str) or
                                         not re.fullmatch(r"[a-z.*]+", values["commentCore"])):
            raise ValueError(f"Q{q}: invalid commentCore")
        for key in ("quantity1", "quantity2", "quantity3"):
            if key in values and (isinstance(values[key], bool) or
                                  not isinstance(values[key], (int, float)) or
                                  not math.isfinite(values[key])):
                raise ValueError(f"Q{q}: invalid {key}")
        templates = statements(NEO_TARGET_INDEX / f"q{q}/parameter.cypher")
        if len(templates) != len(names):
            raise ValueError(f"Q{q}: expected {len(names)} parameter statements")
        result.extend((name, template.format(**values)) for name, template in zip(names, templates))
    return result


def cico_files(system: str) -> list[Path]:
    return ([CICO_DIR[system] / f"q{q}/cico.cypher" for q in CICO_STATIC[system]]
            + [CICO_DIR[system] / f"q{q}/cico-parameter.cypher" for q in CICO_PARAMETER[system]])


def cico_parameter_values(q: int, values: dict) -> dict:
    values = dict(values)
    for key in ("date", "dateEnd"):
        if key in values and (not isinstance(values[key], str) or
                              not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", values[key])):
            raise ValueError(f"Q{q}: invalid {key}")
    for i in (1, 2, 3):
        key = f"quantity{i}"
        if key in values:
            if (isinstance(values[key], bool) or not isinstance(values[key], (int, float))
                    or not math.isfinite(values[key])):
                raise ValueError(f"Q{q}: invalid {key}")
            values[f"{key}_upper"] = values[key] + 10
    return values


def with_cico(system: str, phase: str, steps: list[tuple[str, str]],
              params: dict[int, dict] | None, query: int | None) -> list[tuple[str, str]]:
    """Drop the manual builds of CICO-built columns and add the CICO statements."""
    if system not in CICO_DIR:
        return steps
    covered = set().union(*(CICO_COLUMNS[q] for q in CICO_STATIC[system] + CICO_PARAMETER[system]))
    kept = [(name, sql) for name, sql in steps
            if not set(name.split(":", 1)[1].split(",")) <= covered]
    if phase == "static":
        for q in CICO_STATIC[system]:
            kept.extend((f"cico:q{q}#{i}", sql) for i, sql in
                        enumerate(statements(CICO_DIR[system] / f"q{q}/cico.cypher"), 1))
        return kept
    for q in CICO_PARAMETER[system]:
        if query is not None and q != query:
            continue
        values = cico_parameter_values(q, params[q])
        kept.extend((f"cico:q{q}#{i}", sql.format(**values)) for i, sql in
                    enumerate(statements(CICO_DIR[system] / f"q{q}/cico-parameter.cypher"), 1))
    return kept


def plan(system: str, phase: str, params: dict[int, dict] | None = None,
         query: int | None = None, *, neo4j_native_indexes: bool = False,
         legacy_q5_scalar: bool = False, only_q5_relation: bool = False
         ) -> list[tuple[str, str]]:
    steps = manual_plan(system, phase, params, query, neo4j_native_indexes=neo4j_native_indexes,
                        legacy_q5_scalar=legacy_q5_scalar, only_q5_relation=only_q5_relation)
    return steps if only_q5_relation else with_cico(system, phase, steps, params, query)


def manual_plan(system: str, phase: str, params: dict[int, dict] | None = None,
                query: int | None = None, *, neo4j_native_indexes: bool = False,
                legacy_q5_scalar: bool = False, only_q5_relation: bool = False
                ) -> list[tuple[str, str]]:
    if system == "neo4j" and not legacy_q5_scalar and not only_q5_relation:
        if neo4j_native_indexes:
            raise ValueError("Neo4j TPC-H native derived indexes are unsupported by this setup")
        return neo4j_file_plan(phase, params, query)
    if only_q5_relation:
        if phase != "static" or legacy_q5_scalar:
            raise ValueError("Q5 relation-only setup requires the current static protocol")
        return q5_relation_steps(system) + q5_legacy_cleanup_steps(system)
    steps = []
    if phase == "static":
        q5_relation_added = False
        for statement in statements(STATIC_INDEX):
            if "tpchLocalRev" in statement and not legacy_q5_scalar:
                if not q5_relation_added:
                    steps.extend(q5_relation_steps(system))
                    q5_relation_added = True
                continue
            if statement.startswith("ALTER TABLE"):
                match = re.fullmatch(r"ALTER TABLE (\w+) ADD IF NOT EXISTS (\w+) (\w+) DEFAULT (.*)", statement, re.S)
                if not match: raise ValueError(statement)
                table, column, kind, default = match.groups()
                if system == "kuzu":
                    steps.append((f"schema:{table}.{column}", f"ALTER TABLE {table} ADD {column} {kind} DEFAULT {default}"))
                elif neo4j_native_indexes and (table, column) not in {
                        ("Supplier", "tpchQuarterRev"), ("Orders", "tpchQtySum"),
                        ("Part", "tpchQ19Rev1"), ("Part", "tpchQ19Rev2"),
                        ("Part", "tpchQ19Rev3")}:
                    steps.append((f"schema:{table}.{column}",
                                  f"CREATE INDEX tpch_{table.lower()}_{column.lower()} IF NOT EXISTS FOR (n:{table}) ON (n.{column})"))
            elif statement.startswith("FILL"):
                if system == "neo4j" and statement.startswith("FILL Orders(tpchQtySum)"):
                    steps.extend(neo4j_target_steps(18))
                else:
                    translated, targets = fill_to_set(statement, system)
                    steps.append(("fill:" + ",".join(targets), translated))
            else:
                raise ValueError(statement[:100])
        if not legacy_q5_scalar and not q5_relation_added:
            raise ValueError("legacy static manifest no longer has the Q5 A8 insertion point")
    else:
        assert params is not None
        for q in PARAMETER_KEYS:
            if query is not None and q != query:
                continue
            if system == "neo4j" and q in (15, 19):
                steps.extend(neo4j_target_steps(q, params[q]))
                continue
            for statement in render_parameter_file(q, params[q]):
                query, targets = fill_to_set(statement, system)
                table, column = targets[0].split(".")
                if system == "neo4j" and q == 20:
                    steps.append((f"q20:" + ",".join(targets), neo4j_q20_fill(params[q])))
                    continue
                default = "0"  # all parameter materializations are numeric
                steps.append(("clear:" + ",".join(targets),
                              f"MATCH (n:{table}) SET " + ", ".join(f"n.{target.split('.')[1]} = {default}" for target in targets) + " RETURN count(*)"))
                steps.append((f"q{q}:" + ",".join(targets), query))
    return steps


def neo4j_q5_parallel_fill(driver, query: str, workers: int, sf: int, log) -> None:
    """Fill the Q5 relation from disjoint internal Orders ID ranges.

    A failed shard may have committed batches. Refuse a subsequent attempt
    while any Q5 relation exists, so it cannot silently duplicate those rows.
    """
    if not query.startswith("MATCH (o:Orders)\n"):
        raise ValueError("Q5 FILL source changed; review the parallel partition")
    parallel = query.replace("MATCH (o:Orders)\n",
                             "UNWIND range($start, $end) AS oid\n"
                             "MATCH (o:Orders) WHERE id(o) = oid\n", 1)
    count_query = "MATCH ()-[r:TPCH_Q5_LOCAL_REV]->() RETURN count(r) AS n"
    with driver.session(database="neo4j") as session:
        existing = session.run(count_query).single()["n"]
        log({"step": "q5:preflight", "status": "FAIL" if existing else "PASS",
             "existing_relation_rows": existing,
             "source_sha256": hashlib.sha256(Q5_REL_INDEX.read_bytes()).hexdigest(),
             "shared_definition_sha256": hashlib.sha256((INDEX / "index.cypher").read_bytes()).hexdigest(),
             "setup_script_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
             "parallel_query_sha256": hashlib.sha256(parallel.encode()).hexdigest()})
        if existing:
            raise RuntimeError(f"Q5 relation has {existing} rows; inspect and clear partial FILL before retry")
        row = session.run("MATCH (o:Orders) RETURN min(id(o)) AS lo, max(id(o)) AS hi, count(o) AS n").single()
        lo, hi, orders = row["lo"], row["hi"], row["n"]
        if not orders or hi - lo + 1 < orders:
            raise RuntimeError(f"invalid Orders ID span: {lo}, {hi}, {orders}")
        plan = session.run("EXPLAIN " + parallel,
                           {"start": lo, "end": min(lo + 999, hi)}).consume().plan
        def operators(node):
            return [node.get("operatorType", "")] + [op for child in node.get("children", [])
                    for op in operators(child)]
        if not any("NodeByIdSeek" in op for op in operators(plan)):
            raise RuntimeError("Q5 parallel FILL does not seek Orders by internal ID")
    span = hi - lo + 1
    ranges = [(worker, lo + span * worker // workers,
               lo + span * (worker + 1) // workers - 1) for worker in range(workers)]
    if ranges[0][1] != lo or ranges[-1][2] != hi or any(
            ranges[i][2] + 1 != ranges[i + 1][1] for i in range(workers - 1)):
        raise RuntimeError("Q5 worker ranges overlap or leave gaps")
    log({"step": "q5:partition", "status": "PASS", "workers": workers,
         "orders_count": orders, "id_min": lo, "id_max": hi, "ranges": ranges})
    def fill(job):
        worker, start, end = job
        started = time.perf_counter()
        with driver.session(database="neo4j") as session:
            session.run(parallel, {"start": start, "end": end}).consume()
        return {"step": "q5:worker", "worker": worker, "id_start": start,
                "id_end": end, "status": "PASS", "seconds": time.perf_counter() - started}
    failures = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(fill, job): job for job in ranges}
        for future in as_completed(futures):
            job = futures[future]
            try:
                record = future.result()
            except Exception as exc:
                record = {"step": "q5:worker", "worker": job[0], "id_start": job[1],
                          "id_end": job[2], "status": "FAIL", "error": str(exc)}
                failures.append(record)
            log(record)
    with driver.session(database="neo4j") as session:
        filled = session.run(count_query).single()["n"]
    log({"step": "q5:parallel-fill-total", "relation_rows": filled,
         "failed_workers": len(failures), "status": "FAIL" if failures else "PASS"})
    if failures:
        raise RuntimeError(f"{len(failures)} Q5 workers failed; {filled} partial rows retained for diagnosis")
    if sf == 10 and filled != 55_419_424:
        raise RuntimeError(f"Q5 SF10 relation has {filled} rows; expected 55,419,424")


def neo4j_q5_check_against_baseline(driver, sample_file: Path, sf: int, log) -> None:
    """Before retiring the legacy scalar, compare all SF10 parameter groups."""
    import run_exp1_tpch as bench
    expected = {}
    for line in sample_file.read_text().splitlines():
        item = json.loads(line)
        if item.get("query") == 5 and item.get("phase") == "performance" and item.get("iteration") == 1:
            group = item["sample"]
            if group in expected: raise ValueError(f"duplicate Q5 baseline group {group}")
            expected[group] = item["rows"]
    if set(expected) != set(range(1, 11)):
        raise ValueError("Q5 migration needs baseline output for all ten parameter groups")
    query_path = REPO / "Neo4j/queries/optimized/tpch/q5.cypher"
    query = query_path.read_text()
    log({"step": "q5:correctness-source", "status": "PASS",
         "baseline_samples": str(sample_file),
         "baseline_sha256": hashlib.sha256(sample_file.read_bytes()).hexdigest(),
         "query_sha256": hashlib.sha256(query_path.read_bytes()).hexdigest()})
    with driver.session(database="neo4j") as session:
        for group in range(1, 11):
            params = parameter_rows(sf, group)[5]
            started = time.perf_counter()
            actual = [list(row.values()) for row in session.run(query, params)]
            good = bench.equal_rows(expected[group], actual)
            log({"step": "q5:correctness", "group": group, "status": "PASS" if good else "FAIL",
                 "seconds": time.perf_counter() - started,
                 "expected_rows": len(expected[group]), "actual_rows": len(actual)})
            if not good:
                raise RuntimeError(f"Q5 group {group} differs from baseline; legacy scalar retained")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--system", choices=("kuzu", "neo4j"), required=True)
    parser.add_argument("--phase", choices=("static", "parameter"), required=True)
    parser.add_argument("--database", help="Kuzu optimized database path")
    parser.add_argument("--bolt-uri", help="Neo4j optimized Bolt URI")
    parser.add_argument("--sf", type=int, default=1)
    parser.add_argument("--sample", type=int, default=1)
    parser.add_argument("--threads", type=int, default=8)
    parser.add_argument("--neo4j-native-indexes", action="store_true",
                        help="reproduce the legacy Neo4j materialization with secondary indexes")
    parser.add_argument("--legacy-q5-scalar", action="store_true",
                        help="reproduce the historical Q5 Orders.tpchLocalRev materialization")
    parser.add_argument("--only-q5-relation", action="store_true",
                        help="replace the old Q5 scalar in an existing optimized database without rebuilding other FILLs")
    parser.add_argument("--q5-workers", type=int, default=1,
                        help="Neo4j Q5 relation FILL workers; 8 is validated on SF10")
    parser.add_argument("--q5-baseline-samples", type=Path,
                        help="accepted baseline samples.jsonl, required before Q5-only migration removes the old scalar")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if args.q5_workers < 1 or args.q5_workers > 64:
        parser.error("--q5-workers must be between 1 and 64")
    if args.q5_workers > 1 and (args.system != "neo4j" or args.phase != "static"):
        parser.error("parallel Q5 FILL requires Neo4j static setup")
    if args.only_q5_relation and args.system == "neo4j" and not args.q5_baseline_samples:
        parser.error("Neo4j Q5-only migration requires --q5-baseline-samples before old scalar removal")
    if args.only_q5_relation and args.system == "neo4j":
        if not args.q5_baseline_samples.is_file():
            parser.error("--q5-baseline-samples must be an existing samples.jsonl file")
        accepted_groups = {item["sample"] for line in args.q5_baseline_samples.read_text().splitlines()
                           if (item := json.loads(line)).get("query") == 5
                           and item.get("phase") == "performance" and item.get("iteration") == 1}
        if accepted_groups != set(range(1, 11)):
            parser.error("--q5-baseline-samples needs Q5 output for all ten parameter groups")
    if args.phase == "parameter":
        params = parameter_rows(args.sf, args.sample)
    else:
        params = None
    steps = plan(args.system, args.phase, params,
                 neo4j_native_indexes=args.neo4j_native_indexes,
                 legacy_q5_scalar=args.legacy_q5_scalar,
                 only_q5_relation=args.only_q5_relation)
    if args.system == "kuzu":
        import kuzu
        if not args.database: parser.error("--database is required for Kuzu")
        db = kuzu.Database(args.database, max_num_threads=args.threads)
        conn = kuzu.Connection(db, num_threads=args.threads)
        def execute(query):
            result = conn.execute(query)
            while result.has_next(): result.get_next()
    else:
        from neo4j import GraphDatabase
        if not args.bolt_uri: parser.error("--bolt-uri is required for Neo4j")
        driver = GraphDatabase.driver(args.bolt_uri, auth=None,
                                      max_connection_pool_size=max(32, args.q5_workers + 2))
        def execute(query):
            with driver.session(database="neo4j") as session:
                session.run(query).consume()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open("a") as handle:
        def log(record):
            handle.write(json.dumps(record, sort_keys=True) + "\n")
            handle.flush()
        for name, query in steps:
            started = time.perf_counter()
            try:
                if name == "fill:TPCH_Q5_LOCAL_REV" and args.system == "neo4j":
                    neo4j_q5_parallel_fill(driver, query, args.q5_workers, args.sf, log)
                else:
                    execute(query)
                if name == "fill:TPCH_Q5_LOCAL_REV" and args.only_q5_relation and args.system == "neo4j":
                    neo4j_q5_check_against_baseline(driver, args.q5_baseline_samples, args.sf, log)
            except Exception as exc:
                log({"step": name, "status": "FAIL", "error": str(exc), "sql": query})
                raise
            log({"step": name, "status": "PASS", "seconds": time.perf_counter()-started,
                 "sample": args.sample if args.phase == "parameter" else None})
            print(name, "PASS", flush=True)
    if args.system == "neo4j": driver.close()
    else: conn.close(); db.close()


if __name__ == "__main__":
    main()
