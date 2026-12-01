#!/usr/bin/env python3
"""Build TPC-H FILL indexes and run the TPC-H workload on a NeuG database.

Phases
  static  ALTER/FILL from NeuG/queries/index/tpch/index.cypher only.
  setup   ALTER/FILL from NeuG/queries/index/tpch/index.cypher, then every
          q*/parameter.cypher for the chosen parameter sample.
  params  Re-fill parameter-dependent indexes for another sample (optionally
          one query via --materialization-query):
          the indexes that own the target columns are dropped first, because
          NeuG refuses to FILL a property that an active FILL index owns.
  run     Execute queries (warm-ups + timed repetitions) and write one JSON line
          per query and parameter sample. --samples reuses one open database.
  paired  On an optimized database, rebuild each query's parameter FILL once
          per sample, then time that sample on the same connection.
          The query set "baseline" runs all 22 baseline files; the
          set "optimized" runs NeuG/queries/optimized/tpch where present and
          otherwise the same baseline query. Both sets use the same query text.

Parameters come from parameters/tpch-sf<SF>/experiment-benchmark.csv and are
rendered into the query text as literals: NeuG rejects DATE($str),
CONTAINS/STARTS WITH/ENDS WITH $p and IN [$a, $b].

Every phase runs in a child process with the local NeuG build on PYTHONPATH and
LD_LIBRARY_PATH (NEUG_ROOT, default: PathFold/ of this repository; NEUG_BUILD_DIR, default
$NEUG_ROOT/build). A query that aborts the process is recorded as CRASH and the
run continues with the next query. C++ logs (including the rewrite evidence
"Successfully applied index rewrite") go to <out>.stderr, delimited by
"=====BEGIN qN=====" / "=====END qN=====" markers. A failed FILL or query
returns a nonzero status.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import statistics
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
QROOT = REPO / "NeuG/queries"
INDEX_DIR = QROOT / "index/tpch"

# '{}' placeholders of each q<N>/parameter.cypher, filled in order.
PARAMETER_KEYS = {
    3: ["date"],
    12: ["shipmode1", "date", "dateEnd", "shipmode2", "date", "dateEnd"],
    13: ["commentCore"],
    14: ["date", "dateEnd"],
    15: ["date", "dateEnd"],
    19: ["quantity1", "quantity1", "quantity2", "quantity2", "quantity3", "quantity3"],
    20: ["date", "dateEnd"],
}


def load_params(sf: str, sample: int) -> dict[int, dict]:
    path = REPO / f"parameters/tpch-sf{sf}/experiment-benchmark.csv"
    out: dict[int, dict] = {}
    with path.open(newline="") as fh:
        for row in csv.DictReader(fh, delimiter="|"):
            if int(row["sample_index"]) != sample:
                continue
            out[int(row["query"].split("-")[1])] = json.loads(row["parameters"])
    q13 = out.get(13, {})
    if "commentCore" not in q13 and "word1" in q13:
        q13["commentCore"] = f"{q13['word1']}.*{q13['word2']}"
    missing = [q for q in range(1, 23) if q not in out]
    if missing:
        raise SystemExit(f"{path}: no sample {sample} for queries {missing}")
    return out


def split_statements(text: str) -> list[str]:
    lines = [line for line in text.splitlines() if not line.lstrip().startswith("//")]
    return [s.strip() for s in "\n".join(lines).split(";") if s.strip()]


def literal(value) -> str:
    if isinstance(value, str):
        return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"
    return repr(value)


def render(text: str, params: dict) -> str:
    def sub(match):
        name = match.group(1)
        if name not in params:
            raise KeyError(f"parameter ${name} missing")
        return literal(params[name])
    return re.sub(r"\$([A-Za-z_]\w*)", sub, text)


def fill_template(q: int, text: str, params: dict) -> str:
    keys = PARAMETER_KEYS.get(q, [])
    if text.count("{}") != len(keys):
        raise SystemExit(f"q{q}/parameter.cypher has {text.count('{}')} placeholders, expected {len(keys)}")
    for key in keys:
        text = text.replace("{}", str(params[key]), 1)
    return text


def parameter_files(index_dir: Path) -> list[tuple[int, Path]]:
    files = [(int(p.parent.name[1:]), p) for p in index_dir.glob("q*/parameter.cypher")]
    return sorted(files)


def query_files(query_set: str, index_dir: Path) -> dict[int, Path]:
    evaluated = (2,3,4,5,7,8,10,11,12,13,14,15,18,19,20)
    if query_set == "baseline":
        return {q: QROOT / f"baseline/tpch/q{q}.cypher" for q in evaluated}
    out = {q: QROOT / f"baseline/tpch/q{q}.cypher" for q in evaluated}
    for path in sorted((QROOT / "optimized/tpch").glob("q*.cypher")):
        out[int(path.stem[1:])] = path
    return out


def to_py(value):
    if hasattr(value, "isoformat"):
        return value.isoformat()
    if isinstance(value, (list, tuple)):
        return [to_py(v) for v in value]
    return value


# ---------------------------------------------------------------- child side
def child(args) -> None:
    import neug

    params = load_params(args.sf, args.sample)
    index_dir = Path(args.index_dir)
    write = args.phase in ("setup", "static", "params", "paired")
    db = neug.Database(args.db, mode="w" if write else "r", max_thread_num=args.threads,
                       checkpoint_on_close=write)
    conn = db.connect()
    out = open(args.out, "a")
    failed = False

    def execute_logged(name: str, statement: str) -> None:
        nonlocal failed
        started = time.perf_counter()
        status, error = "OK", None
        try:
            list(conn.execute(statement, access_mode="update",
                              num_threads=args.threads))
        except Exception as exc:  # keep going: report every failing statement
            status, error = "FAIL", f"{type(exc).__name__}: {exc}"
            failed = True
        seconds = time.perf_counter() - started
        print(f"[{args.phase}] {name} {status} {seconds:.2f}s  {' '.join(statement.split())[:140]}"
              + (f"\n    -> {error[:600]}" if error else ""), flush=True)
        out.write(json.dumps({"file": name, "status": status, "seconds": seconds,
                              "sql": statement, "error": error}) + "\n")
        out.flush()

    if write and args.phase != "paired":
        steps = []
        if args.phase in ("setup", "static"):
            steps.append(("index.cypher", (index_dir / "index.cypher").read_text()))
        if args.phase != "static":
            for q, path in parameter_files(index_dir):
                if args.materialization_query and q != args.materialization_query:
                    continue
                steps.append((f"q{q}/parameter.cypher", fill_template(q, path.read_text(), params[q])))
        for name, text in steps:
            statements = split_statements(text)
            if args.phase == "params":
                # Drop the indexes owning the columns this file is about to fill.
                targets = {(t, c.strip()) for t, cols in re.findall(r"FILL\s+(\w+)\s*\(([^)]*)\)", text)
                           for c in cols.split(",")}
                for row in list(conn.execute("CALL show_indexes() RETURN *", access_mode="read")):
                    table, index_name, kind, cols = row[0], row[1], row[2], str(row[3])
                    owned = {c.strip() for c in cols.strip("[]").split(",")}
                    if kind == "FILL" and any((table, c) in targets for c in owned):
                        execute_logged(name, f"CALL drop_index('{table}', '{index_name}') RETURN *")
            for i, statement in enumerate(statements, 1):
                execute_logged(f"{name}#{i}", statement)
    else:
        files = query_files(args.query_set, index_dir)
        samples = [int(x) for x in args.samples.split(",")] if args.samples else [args.sample]
        for q in [int(x) for x in args.queries.split(",")]:
            if q not in files:
                continue
            for sample in samples:
                params = load_params(args.sf, sample)
                if args.phase == "paired" and q in PARAMETER_KEYS:
                    name = f"q{q}/parameter.cypher"
                    materialization = fill_template(q, (index_dir / name).read_text(), params[q])
                    targets = {(table, column.strip())
                               for table, columns in re.findall(r"FILL\s+(\w+)\s*\(([^)]*)\)", materialization)
                               for column in columns.split(",")}
                    for row in list(conn.execute("CALL show_indexes() RETURN *", access_mode="read")):
                        table, index_name, kind, columns = row[0], row[1], row[2], str(row[3])
                        owned = {column.strip() for column in columns.strip("[]").split(",")}
                        if kind == "FILL" and any((table, column) in targets for column in owned):
                            execute_logged(name, f"CALL drop_index('{table}', '{index_name}') RETURN *")
                    for i, statement in enumerate(split_statements(materialization), 1):
                        execute_logged(f"{name}#{i}", statement)
                text = render(files[q].read_text().strip().rstrip(";"), params[q])
                entry = {"q": q, "query_set": args.query_set, "sample": sample, "query": text}
                print(f"=====BEGIN q{q}/sample{sample}=====", file=sys.stderr, flush=True)
                print(f"[start] q{q}/sample{sample}", flush=True)
                try:
                    times = []
                    iterations = []
                    for iteration in range(args.warmups + args.reps):
                        started = time.perf_counter()
                        rows = [[to_py(v) for v in row] for row in
                                conn.execute(text, access_mode="read",
                                             num_threads=1 if args.phase == "paired" else args.threads)]
                        elapsed = (time.perf_counter() - started) * 1000
                        iterations.append({"phase": "warmup" if iteration < args.warmups else "performance",
                                           "iteration": iteration + 1 if iteration < args.warmups else iteration - args.warmups + 1,
                                           "seconds": elapsed / 1000, "rows": rows})
                        if iteration >= args.warmups:
                            times.append(elapsed)
                    entry.update(status="OK", rows=rows, nrows=len(rows), times_ms=times,
                                 iterations=iterations, median_ms=statistics.median(times))
                    print(f"[run] q{q}/sample{sample} OK rows={len(rows)} median={entry['median_ms']:.1f}ms", flush=True)
                except Exception as exc:
                    failed = True
                    message = str(exc)
                    cut = message.find("Error Message:")
                    entry.update(status="FAIL", error=message[cut + 15:] if cut >= 0 else message)
                    print(f"[run] q{q}/sample{sample} FAIL {entry['error'][:300]}", flush=True)
                print(f"=====END q{q}/sample{sample}=====", file=sys.stderr, flush=True)
                out.write(json.dumps(entry, default=str) + "\n")
                out.flush()
    conn.close()
    db.close()
    out.close()
    if failed:
        raise SystemExit(1)


# --------------------------------------------------------------- parent side
def runtime_env() -> dict:
    root = Path(os.environ.get("NEUG_ROOT", str(Path(__file__).resolve().parents[4] / "PathFold"))).expanduser().resolve()
    build = Path(os.environ.get("NEUG_BUILD_DIR", str(root / "build"))).expanduser().resolve()
    if not (build / "src/libneug.so").exists():
        raise SystemExit(f"NeuG build not found: {build}/src/libneug.so (set NEUG_ROOT / NEUG_BUILD_DIR)")
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        [str(build / "tools/python_bind"), str(root / "tools/python_bind"), env.get("PYTHONPATH", "")])
    libs = [build / "src", build / "lib", build / "tools/python_bind",
            build / "third_party/mimalloc", build / "third_party/protobuf/lib",
            build / "third_party/arrow/lib", build / "third_party/libgrape-lite/lib"]
    env["LD_LIBRARY_PATH"] = os.pathsep.join([str(p) for p in libs] + [env.get("LD_LIBRARY_PATH", "")])
    node_fill_source = root / "src/execution/execute/ops/batch/batch_insert_vertex.cc"
    if node_fill_source.is_file() and "NEUG_BENCHMARK_FAST_NODE_FILL_RESET" in node_fill_source.read_text():
        env["NEUG_BENCHMARK_FAST_NODE_FILL_RESET"] = "1"
    rel_fill_source = root / "src/execution/execute/ops/batch/batch_insert_edge.cc"
    if rel_fill_source.is_file() and "NEUG_BENCHMARK_FAST_FRESH_REL_FILL" in rel_fill_source.read_text():
        env["NEUG_BENCHMARK_FAST_FRESH_REL_FILL"] = "1"
    return env


def parent(args) -> int:
    env = runtime_env()
    stderr_path = Path(args.out + ".stderr")
    base = [sys.executable, __file__, "--child"] + [a for a in sys.argv[1:] if a != "--child"]
    if "--queries" in base:
        i = base.index("--queries")
        del base[i:i + 2]
    if args.phase != "run":
        with stderr_path.open("a") as err:
            return subprocess.call(base + ["--queries", args.queries], env=env, stderr=err)
    if args.samples:
        with stderr_path.open("a") as err:
            return subprocess.call(base + ["--queries", args.queries], env=env, stderr=err)
    todo = [int(x) for x in args.queries.split(",")]
    files = query_files(args.query_set, Path(args.index_dir))
    todo = [q for q in todo if q in files]

    def finished() -> set[int]:
        if not os.path.exists(args.out):
            return set()
        return {json.loads(line)["q"] for line in open(args.out) if line.strip()}

    todo = [q for q in todo if q not in finished()]
    while todo:
        with stderr_path.open("a") as err:
            rc = subprocess.call(base + ["--queries", ",".join(map(str, todo))], env=env, stderr=err)
        rest = [q for q in todo if q not in finished()]
        if not rest:
            break
        print(f"[run] q{rest[0]} CRASH (child rc={rc})", flush=True)
        with open(args.out, "a") as fh:
            fh.write(json.dumps({"q": rest[0], "query_set": args.query_set, "status": "CRASH",
                                 "error": f"process exited rc={rc}"}) + "\n")
        todo = rest[1:]
    return 1 if any(json.loads(line).get("status") != "OK" for line in open(args.out) if line.strip()) else 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", required=True, help="NeuG database directory (an independent copy)")
    ap.add_argument("--phase", choices=["setup", "static", "params", "run", "paired"], required=True)
    ap.add_argument("--sf", default="1", help="parameter set: parameters/tpch-sf<SF>/")
    ap.add_argument("--sample", type=int, default=1, help="sample_index in experiment-benchmark.csv")
    ap.add_argument("--samples", help="comma-separated sample indices to run with one database open")
    ap.add_argument("--query-set", choices=["baseline", "optimized"], default="baseline")
    ap.add_argument("--queries", default=",".join(str(i) for i in (2,3,4,5,7,8,10,11,12,13,14,15,18,19,20)))
    ap.add_argument("--materialization-query", type=int, choices=sorted(PARAMETER_KEYS),
                    help="for --phase params, rebuild only this query's parameter index")
    ap.add_argument("--warmups", type=int, default=1)
    ap.add_argument("--reps", type=int, default=3)
    ap.add_argument("--threads", type=int, default=1)
    ap.add_argument("--index-dir", default=str(INDEX_DIR))
    ap.add_argument("--out", required=True, help="JSON-lines output (appended); C++ logs go to <out>.stderr")
    ap.add_argument("--child", action="store_true", help=argparse.SUPPRESS)
    args = ap.parse_args()
    if args.child:
        child(args)
        return 0
    return parent(args)


if __name__ == "__main__":
    sys.exit(main())
