#!/usr/bin/env python3
"""Compute TPC-H reference answers with DuckDB for the NeuG comparison.

    python3 tpch_reference_answers.py --duckdb /data/tpch/sf10/duck.db --sf 10 --out duckdb-answers-sf10.json

Uses DuckDB's built-in query text (PRAGMA tpch(N)), whose substitution values
are the TPC-H 3.0.1 Clause 2.4 validation values, i.e. sample 1 of
parameters/tpch-sf<SF>/experiment-benchmark.csv. Q11's FRACTION is 0.0001/SF;
DuckDB hard-codes 0.0001, so Q11 is rewritten with the fraction from the
parameter file.
"""
import argparse
import csv
import datetime
import decimal
import json
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]


def norm(value):
    if isinstance(value, datetime.date):
        return value.isoformat()
    if isinstance(value, decimal.Decimal):
        return float(value)
    return value


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--duckdb", required=True)
    ap.add_argument("--sf", required=True)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    import duckdb

    fraction = None
    with (REPO / f"parameters/tpch-sf{args.sf}/experiment-benchmark.csv").open(newline="") as fh:
        for row in csv.DictReader(fh, delimiter="|"):
            if row["query"] == "tpch-11" and row["sample_index"] == "1":
                fraction = json.loads(row["parameters"])["fraction"]
    con = duckdb.connect(args.duckdb, read_only=True)
    con.execute("LOAD tpch")
    out = {}
    for q in range(1, 23):
        sql = con.execute("SELECT query FROM tpch_queries() WHERE query_nr = ?", [q]).fetchone()[0]
        if q == 11:
            if "0.0001000000" not in sql:
                raise SystemExit("unexpected DuckDB Q11 text")
            sql = sql.replace("0.0001000000", repr(float(fraction)))
        started = time.time()
        cursor = con.execute(sql)
        rows = cursor.fetchall()
        out[q] = {"columns": [d[0] for d in cursor.description],
                  "rows": [[norm(v) for v in row] for row in rows],
                  "ms": (time.time() - started) * 1000}
        print(f"q{q}: {len(rows)} rows", flush=True)
    Path(args.out).write_text(json.dumps(out, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
