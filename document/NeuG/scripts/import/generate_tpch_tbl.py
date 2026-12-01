#!/usr/bin/env python3
"""Generate TPC-H .tbl files with DuckDB's dbgen (same data as TPC-H dbgen 3.0.1).

    python3 generate_tpch_tbl.py --sf 10 --out-dir /data/tpch/sf10/tbl --duckdb /data/tpch/sf10/duck.db

Writes region.tbl ... lineitem.tbl ('|'-delimited, no header) for prepare_tpch.py.
The DuckDB database is kept: tpch_reference_answers.py computes the reference
answers from it. Requires the duckdb Python package (pip install duckdb).
"""
import argparse
import sys
import time
from pathlib import Path

TABLES = ["region", "nation", "supplier", "customer", "part", "partsupp", "orders", "lineitem"]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--sf", type=float, required=True)
    ap.add_argument("--out-dir", type=Path, required=True)
    ap.add_argument("--duckdb", type=Path, required=True, help="DuckDB file to create (kept for reference answers)")
    args = ap.parse_args()
    import duckdb

    if args.duckdb.exists():
        print(f"{args.duckdb} exists; remove it first", file=sys.stderr)
        return 1
    args.out_dir.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect(str(args.duckdb))
    con.execute("INSTALL tpch; LOAD tpch;")
    started = time.time()
    con.execute(f"CALL dbgen(sf={args.sf})")
    print(f"dbgen sf={args.sf}: {time.time() - started:.1f}s", flush=True)
    for table in TABLES:
        target = args.out_dir / f"{table}.tbl"
        con.execute(f"COPY {table} TO '{target}' (DELIMITER '|', HEADER false, QUOTE '', ESCAPE '')")
        print(f"{table}: {con.execute(f'SELECT count(*) FROM {table}').fetchone()[0]} rows", flush=True)
    con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
