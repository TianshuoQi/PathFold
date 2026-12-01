#!/usr/bin/env python3
"""Compare run_tpch.py outputs with DuckDB reference answers and summarize.

    python3 compare_tpch.py --reference duckdb-answers-sf10.json \
        --baseline base.jsonl --optimized opt.jsonl

For every query prints the baseline and optimized median, the speedup, the
FILL indexes the rewriter actually applied (from opt.jsonl.stderr) and whether
both sides match the reference (floats: relative tolerance 1e-6). A result
that differs only in the order of rows with equal sort keys counts as a match.
Exits 1 if any executed query differs from the reference.
"""
import argparse
import json
import math
import re
import sys
from pathlib import Path


def norm(value):
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, str):
        text = value.rstrip()
        if len(text) >= 10 and text[4] == "-" and text[7] == "-" and text[:4].isdigit():
            return text[:10]
        return text
    return value


def equal(a, b):
    a, b = norm(a), norm(b)
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return math.isclose(a, b, rel_tol=1e-6, abs_tol=1e-6)
    return a == b


def same_rows(x, y):
    return len(x) == len(y) and all(len(r) == len(s) and all(equal(p, q) for p, q in zip(r, s))
                                    for r, s in zip(x, y))


def compare(rows, reference):
    if same_rows(rows, reference):
        return "MATCH"
    key = lambda r: repr(tuple(round(v, 2) if isinstance(v, float) else norm(v) for v in r))
    if same_rows(sorted(rows, key=key), sorted(reference, key=key)):
        return "MATCH (ties reordered)"
    return f"DIFF ({len(rows)} vs {len(reference)} rows)"


def load(path):
    if not path or not Path(path).exists():
        return {}
    return {json.loads(line)["q"]: json.loads(line) for line in open(path) if line.strip()}


def rewrites(stderr_path):
    found, current = {}, None
    if not stderr_path or not Path(stderr_path).exists():
        return found
    for line in open(stderr_path, errors="replace"):
        m = re.match(r"=====BEGIN q(\d+)=====", line)
        if m:
            current = int(m.group(1))
            continue
        m = re.search(r"Successfully applied (?:multi-label )?index rewrite with(?: index)?:? (\S+)", line)
        if m and current:
            found.setdefault(current, set()).add(re.sub(r"^fill_|___neug.*|_no_columns_\w+", "", m.group(1)))
    return found


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--reference", required=True)
    ap.add_argument("--baseline", required=True)
    ap.add_argument("--optimized")
    args = ap.parse_args()
    reference = json.load(open(args.reference))
    base, opt = load(args.baseline), load(args.optimized)
    used = rewrites(args.optimized + ".stderr" if args.optimized else None)
    failures = 0
    print(f"{'q':>4} {'base_ms':>10} {'opt_ms':>10} {'speedup':>9}  {'baseline':<22} {'optimized':<22} rewrites")
    for q in range(1, 23):
        ref = reference[str(q)]["rows"]
        b, o = base.get(q, {}), opt.get(q, {})
        b_state = compare(b["rows"], ref) if b.get("status") == "OK" else b.get("status", "-")
        o_state = compare(o["rows"], ref) if o.get("status") == "OK" else o.get("status", "-")
        failures += sum(1 for s in (b_state, o_state) if s not in ("-", "MATCH", "MATCH (ties reordered)"))
        bm, om = b.get("median_ms"), o.get("median_ms")
        speed = f"{bm / om:8.2f}x" if bm and om else "        -"
        print(f"{q:>4} {('%.1f' % bm) if bm else '-':>10} {('%.1f' % om) if om else '-':>10} {speed}  "
              f"{b_state:<22} {o_state:<22} {','.join(sorted(used.get(q, []))) or '-'}")
    print("RESULT", "PASS" if failures == 0 else f"FAIL ({failures} mismatching results)")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
