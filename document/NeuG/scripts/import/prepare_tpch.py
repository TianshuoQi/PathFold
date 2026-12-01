#!/usr/bin/env python3
"""Convert TPC-H dbgen .tbl files into the NeuG vertex/edge CSV layout.

Every foreign key of the TPC-H schema becomes a MANY_TO_ONE edge. Lineitem and
PartSupp have composite keys, so they get deterministic synthetic ids:

    Lineitem.id = l_orderkey * 8 + l_linenumber        (l_linenumber is 1..7)
    PartSupp.id = ps_partkey * 1_000_000_000 + ps_suppkey

The output matches NeuG/scripts/import/configs/tpch/import-tpch-sf*.yaml.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

PS_FACTOR = 1_000_000_000
LI_FACTOR = 8

# dbgen column order for each table.
COLUMNS = {
    "region": ["r_regionkey", "r_name", "r_comment"],
    "nation": ["n_nationkey", "n_name", "n_regionkey", "n_comment"],
    "supplier": ["s_suppkey", "s_name", "s_address", "s_nationkey", "s_phone",
                 "s_acctbal", "s_comment"],
    "customer": ["c_custkey", "c_name", "c_address", "c_nationkey", "c_phone",
                 "c_acctbal", "c_mktsegment", "c_comment"],
    "part": ["p_partkey", "p_name", "p_mfgr", "p_brand", "p_type", "p_size",
             "p_container", "p_retailprice", "p_comment"],
    "partsupp": ["ps_partkey", "ps_suppkey", "ps_availqty", "ps_supplycost",
                 "ps_comment"],
    "orders": ["o_orderkey", "o_custkey", "o_orderstatus", "o_totalprice",
               "o_orderdate", "o_orderpriority", "o_clerk", "o_shippriority",
               "o_comment"],
    "lineitem": ["l_orderkey", "l_partkey", "l_suppkey", "l_linenumber",
                 "l_quantity", "l_extendedprice", "l_discount", "l_tax",
                 "l_returnflag", "l_linestatus", "l_shipdate", "l_commitdate",
                 "l_receiptdate", "l_shipinstruct", "l_shipmode", "l_comment"],
}


def ps_id(partkey: str, suppkey: str) -> int:
    supp = int(suppkey)
    if supp >= PS_FACTOR:
        raise ValueError(f"ps_suppkey {supp} does not fit the PartSupp id encoding")
    return int(partkey) * PS_FACTOR + supp


def li_id(orderkey: str, linenumber: str) -> int:
    line = int(linenumber)
    if not 1 <= line < LI_FACTOR:
        raise ValueError(f"l_linenumber {line} does not fit the Lineitem id encoding")
    return int(orderkey) * LI_FACTOR + line


def read_tbl(path: Path, table: str):
    width = len(COLUMNS[table])
    with path.open("r", encoding="utf-8", newline="") as handle:
        for lineno, line in enumerate(handle, start=1):
            line = line.rstrip("\r\n")
            if not line:
                continue
            if line.endswith("|"):
                line = line[:-1]
            fields = line.split("|")
            if len(fields) != width:
                raise ValueError(f"{path}:{lineno}: expected {width} fields, got {len(fields)}")
            yield dict(zip(COLUMNS[table], fields))


class Writers:
    def __init__(self, out_dir: Path):
        self.out_dir = out_dir
        self.handles = {}
        self.counts = {}

    def open(self, name: str, header: list[str]):
        handle = (self.out_dir / name).open("w", encoding="utf-8", newline="")
        handle.write("|".join(header) + "\n")
        self.handles[name] = handle
        self.counts[name] = 0

    def row(self, name: str, values):
        self.handles[name].write("|".join(str(v) for v in values) + "\n")
        self.counts[name] += 1

    def close(self):
        for handle in self.handles.values():
            handle.close()


def convert(tbl_dir: Path, out_dir: Path) -> dict[str, int]:
    w = Writers(out_dir)
    try:
        w.open("region.csv", ["id", "name", "comment"])
        for r in read_tbl(tbl_dir / "region.tbl", "region"):
            w.row("region.csv", [r["r_regionkey"], r["r_name"], r["r_comment"]])

        w.open("nation.csv", ["id", "name", "comment"])
        w.open("nation_region.csv", ["nation_id", "region_id"])
        for r in read_tbl(tbl_dir / "nation.tbl", "nation"):
            w.row("nation.csv", [r["n_nationkey"], r["n_name"], r["n_comment"]])
            w.row("nation_region.csv", [r["n_nationkey"], r["n_regionkey"]])

        w.open("supplier.csv", ["id", "name", "address", "phone", "acctbal", "comment"])
        w.open("supplier_nation.csv", ["supplier_id", "nation_id"])
        for r in read_tbl(tbl_dir / "supplier.tbl", "supplier"):
            w.row("supplier.csv", [r["s_suppkey"], r["s_name"], r["s_address"], r["s_phone"],
                                   r["s_acctbal"], r["s_comment"]])
            w.row("supplier_nation.csv", [r["s_suppkey"], r["s_nationkey"]])

        w.open("customer.csv", ["id", "name", "address", "phone", "acctbal", "mktsegment",
                                "comment"])
        w.open("customer_nation.csv", ["customer_id", "nation_id"])
        for r in read_tbl(tbl_dir / "customer.tbl", "customer"):
            w.row("customer.csv", [r["c_custkey"], r["c_name"], r["c_address"], r["c_phone"],
                                   r["c_acctbal"], r["c_mktsegment"], r["c_comment"]])
            w.row("customer_nation.csv", [r["c_custkey"], r["c_nationkey"]])

        w.open("part.csv", ["id", "name", "mfgr", "brand", "type", "size", "container",
                            "retailprice", "comment"])
        for r in read_tbl(tbl_dir / "part.tbl", "part"):
            w.row("part.csv", [r["p_partkey"], r["p_name"], r["p_mfgr"], r["p_brand"],
                               r["p_type"], r["p_size"], r["p_container"], r["p_retailprice"],
                               r["p_comment"]])

        w.open("partsupp.csv", ["id", "availqty", "supplycost", "comment"])
        w.open("partsupp_part.csv", ["partsupp_id", "part_id"])
        w.open("partsupp_supplier.csv", ["partsupp_id", "supplier_id"])
        for r in read_tbl(tbl_dir / "partsupp.tbl", "partsupp"):
            pid = ps_id(r["ps_partkey"], r["ps_suppkey"])
            w.row("partsupp.csv", [pid, r["ps_availqty"], r["ps_supplycost"], r["ps_comment"]])
            w.row("partsupp_part.csv", [pid, r["ps_partkey"]])
            w.row("partsupp_supplier.csv", [pid, r["ps_suppkey"]])

        w.open("orders.csv", ["id", "orderstatus", "totalprice", "orderdate", "orderpriority",
                              "clerk", "shippriority", "comment"])
        w.open("orders_customer.csv", ["order_id", "customer_id"])
        for r in read_tbl(tbl_dir / "orders.tbl", "orders"):
            w.row("orders.csv", [r["o_orderkey"], r["o_orderstatus"], r["o_totalprice"],
                                 r["o_orderdate"], r["o_orderpriority"], r["o_clerk"],
                                 r["o_shippriority"], r["o_comment"]])
            w.row("orders_customer.csv", [r["o_orderkey"], r["o_custkey"]])

        w.open("lineitem.csv", ["id", "linenumber", "quantity", "extendedprice", "discount",
                                "tax", "returnflag", "linestatus", "shipdate", "commitdate",
                                "receiptdate", "shipinstruct", "shipmode", "comment"])
        w.open("lineitem_order.csv", ["lineitem_id", "order_id"])
        w.open("lineitem_part.csv", ["lineitem_id", "part_id"])
        w.open("lineitem_supplier.csv", ["lineitem_id", "supplier_id"])
        w.open("lineitem_partsupp.csv", ["lineitem_id", "partsupp_id"])
        for r in read_tbl(tbl_dir / "lineitem.tbl", "lineitem"):
            lid = li_id(r["l_orderkey"], r["l_linenumber"])
            w.row("lineitem.csv", [lid, r["l_linenumber"], r["l_quantity"],
                                   r["l_extendedprice"], r["l_discount"], r["l_tax"],
                                   r["l_returnflag"], r["l_linestatus"], r["l_shipdate"],
                                   r["l_commitdate"], r["l_receiptdate"], r["l_shipinstruct"],
                                   r["l_shipmode"], r["l_comment"]])
            w.row("lineitem_order.csv", [lid, r["l_orderkey"]])
            w.row("lineitem_part.csv", [lid, r["l_partkey"]])
            w.row("lineitem_supplier.csv", [lid, r["l_suppkey"]])
            w.row("lineitem_partsupp.csv", [lid, ps_id(r["l_partkey"], r["l_suppkey"])])
    finally:
        w.close()
    return w.counts


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--tbl-dir", type=Path, required=True,
                        help="directory with dbgen region.tbl ... lineitem.tbl")
    parser.add_argument("--out-dir", type=Path, required=True,
                        help="output directory for the NeuG CSV files")
    parser.add_argument("--overwrite", action="store_true",
                        help="replace an existing output directory")
    args = parser.parse_args()

    tbl_dir = args.tbl_dir.resolve()
    out_dir = args.out_dir.resolve()
    missing = [t for t in COLUMNS if not (tbl_dir / f"{t}.tbl").exists()]
    if missing:
        print(f"missing .tbl files in {tbl_dir}: {', '.join(missing)}", file=sys.stderr)
        return 1
    if out_dir.exists() and not args.overwrite:
        print(f"{out_dir} exists; pass --overwrite to replace it", file=sys.stderr)
        return 1

    staging = out_dir.with_name(f".{out_dir.name}.tmp")
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True)
    counts = convert(tbl_dir, staging)
    if out_dir.exists():
        shutil.rmtree(out_dir)
    staging.rename(out_dir)
    print(json.dumps({"tbl_dir": str(tbl_dir), "out_dir": str(out_dir), "rows": counts},
                     indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
