#!/usr/bin/env python3
"""Run a frozen, paired query experiment with a complete shared index catalog.

The experiment manifest owns query selection, parameters and setup order. Machine
paths live in a separate TOML file. No query setup is ever sent to a baseline.
"""
from __future__ import annotations

import argparse
import contextlib
import csv
import datetime as dt
from decimal import Decimal
import gc
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import platform
import re
import shutil
import statistics
import subprocess
import sys
import time
import uuid
try:
    import tomllib
except ModuleNotFoundError:
    try:
        import tomli as tomllib
    except ModuleNotFoundError:
        tomllib = None

ROOT = Path(__file__).resolve().parents[4]
SYSTEMS = ("neo4j", "kuzu", "neug")
# Exp-1 protocol: 1 warmup + 3 timed rounds per parameter group. A quick check
# may set EXP1_PERFORMANCE_ROUNDS (e.g. 1); the value is recorded in run.json and
# in the baseline identity, so samples of different protocols never mix.
PERFORMANCE_ROUNDS = int(os.environ.get("EXP1_PERFORMANCE_ROUNDS", "3"))
PROTOCOL = f"1 warmup + {PERFORMANCE_ROUNDS} performance rounds"
WORKLOADS = ("bi", "lsqb", "finbench", "hetionet")


def module(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def digest(value):
    return hashlib.sha256(value).hexdigest()


def sql(source):
    text = source.get("text")
    if text is None:
        text = (ROOT / source["path"]).read_text()
    if digest(text.encode()) != source["sha256"]:
        raise ValueError(f"query/setup changed: {source['path']}")
    return text


def decode(value):
    if isinstance(value, dict):
        if set(value) == {"datetime"} and isinstance(value["datetime"], str):
            return dt.datetime.fromisoformat(value["datetime"])
        if set(value) == {"date"} and isinstance(value["date"], str):
            return dt.date.fromisoformat(value["date"])
        return {key: decode(item) for key, item in value.items()}
    if isinstance(value, list):
        return [decode(item) for item in value]
    return value


def decode_parameters(values):
    # A parameter named "date" is a map key, not the tagged date value itself.
    return {key: decode(value) for key, value in values.items()}


def safe(value):
    if type(value).__module__.startswith("neo4j.time") and hasattr(value, "iso_format"):
        return value.iso_format()
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, (dt.datetime, dt.date)):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(key): safe(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [safe(item) for item in value]
    return value


def emit(path, record):
    with path.open("a") as handle:
        handle.write(json.dumps(safe(record), ensure_ascii=False, allow_nan=False) + "\n")


def equal(left, right):
    """Preserve row order, multiplicities, nulls and exact integer IDs."""
    if isinstance(left, bool) or isinstance(right, bool):
        return type(left) is type(right) and left == right
    if isinstance(left, int) and isinstance(right, int):
        return left == right
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        if isinstance(left, int) and abs(left) > 2**53:
            return isinstance(right, float) and right.is_integer() and left == int(right)
        if isinstance(right, int) and abs(right) > 2**53:
            return isinstance(left, float) and left.is_integer() and int(left) == right
        return abs(left - right) <= 1e-8 + 1e-9 * max(abs(left), abs(right))
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(equal(a, b) for a, b in zip(left, right))
    return type(left) is type(right) and left == right


def canonical(rows):
    # Neo4j aliases differ between the two equivalent queries. Column order is
    # their result contract; aliases are not query-result values.
    return safe([list(row.values()) if isinstance(row, dict) else row for row in rows])


def kuzu_rows(raw):
    """Consume native values before serialization (SUM returns Decimal/INT128)."""
    results = raw if isinstance(raw, list) else [raw]
    try:
        result = results[-1]
        rows = []
        while result.has_next():
            rows.append(result.get_next())
        return canonical(rows)
    finally:
        for result in results:
            result.close()


def comparable(query, rows):
    # IC14 orders by weight only. Equal-weight paths may arrive in either order.
    return sorted(rows, key=lambda row: (-row[1], row[0])) if query == "IC14" else rows


def database(config, system, workload, side):
    overrides = config.get("databases", {}).get(system, {})
    dataset = "hetionet" if workload == "hetionet" else f"{workload}-sf10"
    default = Path(config["paths"]["database_root"]) / system / dataset / side
    return Path(overrides.get(f"{workload}_{side}", default)).expanduser().resolve()


def workload_name(workload):
    return "hetionet" if workload == "hetionet" else workload + "-sf1"


def runtime_identity(runtime):
    identity = dict(runtime)
    if "configuration" in identity:
        identity["configuration"] = "\n".join(
            line for line in identity["configuration"].splitlines()
            if not line.startswith(("server.directories.logs=", "server.directories.run=", "server.directories.plugins="))
        )
    return identity


def baseline_identity(manifest, system, workload):
    """An optimized-only change must not invalidate matching baseline samples."""
    return {"dataset_counts": manifest["dataset_counts"][workload],
            "protocol": PROTOCOL,
            "queries": [{"query": q["query"],
                         "baseline_sha256": q["engines"][system]["baseline"]["sha256"],
                         "renderer": q["engines"][system].get("renderer"),
                         "cases": q["engines"][system]["cases"]}
                        for q in selected_queries(manifest, system, workload)]}


def selected_queries(manifest, system, workload):
    return [q for q in manifest["queries"]
            if q["workload"] == workload and system in q["engines"]]


def validated_parameter_sources(manifest):
    """Check embedded bindings against the one fixed CSV for each parameterized query."""
    cached, hashes = {}, {}
    for query in manifest["queries"]:
        source = query.get("parameter_source")
        if source is None:
            continue
        if source not in cached:
            path = ROOT / source
            with path.open(newline="") as handle:
                rows = list(csv.DictReader(handle, delimiter="|"))
            groups = {}
            for row in rows:
                groups.setdefault(row["query"], []).append(row)
            cached[source] = groups
            hashes[source] = digest(path.read_bytes())
        name = query.get("parameter_query")
        if name is None:
            number = query["query"][2:] if query["query"].startswith("BI") else query["query"][3:]
            name = ("bi-" if query["workload"] == "bi" else "complex_") + number
        rows = cached[source].get(name, [])
        for system, entry in query["engines"].items():
            cases = entry["cases"]
            if len(rows) != len(cases) or any(
                    int(row["sample_index"]) != index or json.loads(row["parameters"]) != case["raw"]
                    for index, (row, case) in enumerate(zip(rows, cases), 1)):
                raise ValueError(f"{query['query']}/{system}: parameter source differs from manifest cases")
    return hashes


def validate_part1_resources(config):
    if not config.get("neug_require_prepared_build"):
        return
    memory = config.get("neo4j_memory")
    if not isinstance(memory, list) or len(memory) != 3 or any(
            not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]*G", value)
            for value in memory):
        raise ValueError("Part1 requires explicit Neo4j heap, page cache and transaction limits")
    for key in ("kuzu_threads", "kuzu_buffer_pool_gib", "neug_query_threads", "neug_fill_threads",
                "tpch_q5_workers", "tpch_import_threads"):
        value = config.get(key)
        if type(value) is not int or value < 1:
            raise ValueError(f"Part1 requires a positive {key}")
    if type(config.get("kuzu_build_threads", config["kuzu_threads"])) is not int or config.get("kuzu_build_threads", config["kuzu_threads"]) < 1:
        raise ValueError("Part1 requires a positive kuzu_build_threads")
    if config["tpch_q5_workers"] > 64:
        raise ValueError("tpch_q5_workers must be at most 64")
    if config.get("neug_skip_fill_maintainers") is not True:
        raise ValueError("Part1 requires neug_skip_fill_maintainers=true")


def render_neug(engine, query, source, case):
    """Render frozen SQL while preserving pattern_agg inner-scope variables."""
    text = sql(source)
    renderer = query["engines"][engine.system].get("renderer")
    values = decode_parameters(case["bindings"])
    if renderer in ("node_indexes", "pattern_window"):
        helper = module("speedup_node_literals", "NeuG/scripts/benchmark/render_bi_node_indexes.py")
        if renderer == "node_indexes":
            if query["query"] == "BI2":
                start = helper.timestamp(values["date"])
                values.update(windowStart=start, windowMid=start + dt.timedelta(days=100),
                              windowEnd=start + dt.timedelta(days=200))
            elif query["query"] == "BI8":
                for key in ("startDate", "endDate"):
                    values[key] = helper.timestamp(values[key])
            elif query["query"] == "BI16":
                for letter in ("A", "B"):
                    start = dt.datetime.combine(dt.date.fromisoformat(case["display"]["date" + letter]), dt.time())
                    values.update({"date" + letter + "Start": start,
                                   "date" + letter + "End": start + dt.timedelta(days=1)})
        else:
            values = {key: values[key] for key in ("person1Id", "person2Id", "startDate", "endDate")}
        return re.sub(r"\$([A-Za-z_]\w*)",
                      lambda match: helper.sql_literal(values[match[1]]) if match[1] in values else match[0], text)
    if renderer == "city_targets":
        for key in ("city2Id", "city1Id"):
            text = text.replace("{}", str(values[key]), 1)
        return text
    return engine.helper.fill_template(engine.helper.WORKLOADS[workload_name(engine.workload)],
        source.get("relation", "/".join(Path(source["path"]).parts[-2:])), text,
        # Decode per key: decode() treats a dict whose only key is "date"
        # (BI4 display {"date": ...}) as an encoded date value.
        {key: decode(value) for key, value in case["display"].items()})


def source_identity(engine_root):
    """Identify the PathFold source tree a build comes from.

    In this repository the engine is the PathFold/ directory, so the git tree
    hash of that directory names the source; a copy without git records none.
    """
    root = Path(engine_root).expanduser().resolve()
    def git(*args):
        return subprocess.run(["git", "-C", str(root), *args], text=True,
                              capture_output=True, check=True).stdout.strip()
    try:
        identity = {"source_tree": git("rev-parse", "HEAD:./"), "source_commit": git("rev-parse", "HEAD")}
        changed = git("status", "--porcelain", "--", "include", "src", "tools", "cmake", "CMakeLists.txt")
    except (OSError, subprocess.CalledProcessError):
        return {"source_tree": None, "source_note": f"{root} is not a git checkout"}
    identity["source_modified"] = sorted(line[3:] for line in changed.splitlines())
    return identity


def validate_neug_source(build, engine_root, *, allow_local_patches=False):
    """Record the PathFold source tree, or validate a historical pinned build."""
    def revision(ref):
        return subprocess.check_output(
            ["git", "-C", str(engine_root), "rev-parse", ref], text=True).strip()

    if "branch" not in build and "commit" not in build:
        return source_identity(engine_root)
    commit = revision("HEAD")
    if "branch" in build:
        ref = f"refs/remotes/{build.get('remote', 'origin')}/{build['branch']}"
        tip = revision(ref)
        if allow_local_patches:
            # Explicitly prepared fixes may sit above develop. They must include
            # its fetched tip; the caller also preserves the working-tree diff.
            subprocess.run(["git", "-C", str(engine_root), "merge-base", "--is-ancestor", tip, commit], check=True)
            return {"source_commit": commit, "source_ref": ref, "develop_commit": tip,
                    "local_patches": True}
        if commit != tip:
            raise ValueError(f"NeuG checkout differs from {ref}; update and rebuild before running")
        return {"source_commit": commit, "source_ref": ref}
    if commit != build["commit"]:
        raise ValueError("NeuG checkout differs from the frozen build commit")
    subprocess.run(["git", "-C", str(engine_root), "apply", "--reverse", "--check",
                    str(ROOT / build["patch"])], check=True)
    return {}


def validate_prepared_neug(config, build):
    """Check the explicitly selected NeuG Release artifacts against the receipt."""
    paths = config["paths"]
    directory = Path(paths["neug_build_dir"]).expanduser().resolve()
    receipt_path = Path(paths["database_root"]).expanduser().resolve() / "neug-build.json"
    receipt = json.loads(receipt_path.read_text())
    artifacts = {"library_sha256": directory / "src/libneug.so",
                 "loader_sha256": directory / "tools/utils/bulk_loader"}
    binding = next((directory / "tools/python_bind").glob("neug_py_bind*.so"), None)
    if binding is None:
        raise FileNotFoundError("NeuG Python binding is absent from the selected build")
    artifacts["binding_sha256"] = binding
    if receipt.get("build_dir") != str(directory) or any(
            receipt.get(key) != digest(path.read_bytes()) for key, path in artifacts.items()):
        raise ValueError("NeuG Release artifacts differ from the prepared Part1 build")
    return {**{key: receipt.get(key) for key in ("source_tree", "source_commit", "source_modified", "source_note")},
            "build_dir": str(directory), "library_sha256": receipt["library_sha256"]}


def machine_identity():
    limits = {}
    for name in ("memory.max", "memory.swap.max", "cpu.max", "cpuset.cpus.effective"):
        path = Path("/sys/fs/cgroup") / name
        if path.is_file():
            limits[name] = path.read_text().strip()
    model = next((line.split(":", 1)[1].strip() for line in Path("/proc/cpuinfo").read_text().splitlines()
                  if line.startswith("model name")), "unknown")
    return {"host": platform.node(), "cpu": model, "affinity": sorted(os.sched_getaffinity(0)),
            "ram_bytes": os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES"),
            "cgroup_limits": limits}


class ThreadLimitedConnection:
    """Use one native connection for setup and timed queries at different limits."""
    def __init__(self, connection, threads):
        self.connection, self.threads = connection, threads

    def execute(self, *args, **kwargs):
        kwargs.setdefault("num_threads", self.threads)
        return self.connection.execute(*args, **kwargs)

    def close(self):
        self.connection.close()


class Engine:
    def __init__(self, system, workload, side, config, output):
        self.system, self.workload, self.side = system, workload, side
        self.config, self.output = config, output
        self.db_path = database(config, system, workload, side)
        self.stack = contextlib.ExitStack()
        self.conn = self.db = self.process = self.driver = None
        self.schema = {}

    def __enter__(self):
        try:
            return self.open()
        except BaseException:
            self.stack.close()
            raise

    def open(self):
        system, workload = self.system, self.workload
        if system == "neo4j":
            from dataclasses import replace
            from neo4j import GraphDatabase
            self.helper = module("speedup_neo4j", "Neo4j/scripts/benchmark/run_optimization.py")
            rw = self.helper.rw
            memory = self.config.get("neo4j_memory")
            if memory is None:
                memory = ("64G", "32G", "64G") if workload == "lsqb" else ("24G", "12G", "20G")
            if len(memory) != 3 or any(not isinstance(value, str) for value in memory):
                raise ValueError("neo4j_memory requires heap, page cache and transaction limit")
            self.w = replace(rw.WORKLOADS[workload_name(workload)], db_dir=self.db_path,
                             heap=memory[0], pagecache=memory[1], tx_memory=memory[2])
            paths = self.config["paths"]
            neo4j_home, java_home = Path(paths["neo4j_home"]), Path(paths["java_home"])
            plugins = [Path(p) for p in paths.get("plugin_dirs", [])]
            plugin_dir = rw.prepare_plugins(self.w, self.output, neo4j_home, plugins)
            self.process, conf = rw.start_neo4j(self.w, self.output, neo4j_home, java_home, plugin_dir)
            self.stack.callback(rw.stop_process, self.process)
            self.driver = GraphDatabase.driver(f"bolt://127.0.0.1:{self.w.bolt_port}", auth=None)
            self.stack.callback(rw.close_neo4j_resource, self.driver)
            self.conn = self.driver.session(database="neo4j")
            self.stack.callback(rw.close_neo4j_resource, self.conn)
            self.runtime = {"configuration": (conf / "neo4j.conf").read_text(),
                            "components": self.execute("CALL dbms.components()", {}, timed=False)[1],
                            "java_version": subprocess.check_output([str(java_home / "bin/java"), "-version"],
                                                                    stderr=subprocess.STDOUT, text=True),
                            "plugins": {p.name: digest(p.read_bytes()) for p in plugin_dir.glob("*.jar")}}
            if self.runtime["components"][0][1] != ["5.26.28"]:
                raise ValueError("expected Neo4j 5.26.28")
        elif system == "kuzu":
            import kuzu
            if kuzu.__version__ != "0.10.0":
                raise ValueError(f"expected Kuzu 0.10.0, got {kuzu.__version__}")
            self.helper = module("speedup_kuzu", "Kuzu/scripts/benchmark/run_benchmark.py")
            buffer_gib = self.config.get("kuzu_buffer_pool_gib")
            if buffer_gib is None:
                buffer_gib = {"ic": 0, "bi": 0, "lsqb": 64, "finbench": 16, "hetionet": 16}[workload]
            if type(buffer_gib) is not int or buffer_gib < 0:
                raise ValueError("kuzu_buffer_pool_gib must be a nonnegative integer")
            threads = self.config.get("kuzu_threads", 1)
            build_threads = self.config.get("kuzu_build_threads", threads)
            if type(threads) is not int or threads < 1:
                raise ValueError("kuzu_threads must be a positive integer")
            if type(build_threads) is not int or build_threads < 1:
                raise ValueError("kuzu_build_threads must be a positive integer")
            self.db = kuzu.Database(str(self.db_path), read_only=self.side == "baseline",
                                    buffer_pool_size=buffer_gib * 1024**3, max_num_threads=max(threads, build_threads))
            self.stack.callback(self.db.close)
            self.conn = kuzu.Connection(self.db, num_threads=threads)
            self.stack.callback(self.conn.close)
            self.conn.execute("CALL var_length_extend_max_depth=100")
            self.conn.set_query_timeout(self.config.get("timeout_seconds", 1800) * 1000)
            if self.side == "optimized":
                # Read the live connection's schema; do not open a second handle.
                for row in kuzu_rows(self.conn.execute("CALL show_tables() RETURN *")):
                    table = row[1]
                    info = self.conn.execute(f"CALL table_info('{table}') RETURN *")
                    self.schema[table] = {r[1] for r in kuzu_rows(info)}
            self.runtime = {"version": kuzu.__version__, "buffer_pool_bytes": buffer_gib * 1024**3,
                            "build_threads": build_threads}
        else:
            paths = self.config["paths"]
            os.environ["NEUG_ROOT"] = str(Path(paths["neug_root"]).expanduser())
            os.environ["NEUG_BUILD_DIR"] = str(Path(paths["neug_build_dir"]).expanduser())
            self.helper = module("speedup_neug", "NeuG/scripts/benchmark/run_workload.py")
            self.helper.ensure_local_neug_runtime()
            binding = self.helper.import_local_neug(None)
            self.fill_threads = self.config.get("neug_fill_threads", 64)
            if type(self.fill_threads) is not int or self.fill_threads < 1:
                raise ValueError("neug_fill_threads must be a positive integer")
            if self.config.get("neug_skip_fill_maintainers", False):
                os.environ["NEUG_BENCHMARK_SKIP_FILL_MAINTAINERS"] = "1"
            self.db, connection = self.helper.open_neug_database(
                binding, str(self.db_path), self.side == "baseline", self.fill_threads)
            self.conn = ThreadLimitedConnection(connection, self.fill_threads)
            self.stack.callback(self.close_neug)
            library = Path(paths["neug_build_dir"]) / "src/libneug.so"
            self.runtime = {"version": self.helper.local_neug_version(binding),
                            "library_sha256": digest(library.read_bytes()),
                            **self.config.get("neug_source", {})}
        self.runtime.update({"runner_sha256": digest(Path(__file__).read_bytes()),
                             "renderer_sha256": digest((ROOT / "NeuG/scripts/benchmark/render_bi_node_indexes.py").read_bytes()) if system == "neug" else None,
                             "system": system, "workload": workload, "side": self.side,
                             "machine": machine_identity(), "timeout_seconds": self.config.get("timeout_seconds", 1800),
                             "database": str(self.db_path),
                             "query_threads": self.config.get("kuzu_threads", 1) if system == "kuzu" else (
                                 self.config.get("neug_query_threads", 1) if system == "neug" else 1),
                             "database_threads": self.config.get("kuzu_threads", 1) if system == "kuzu" else (self.fill_threads if system == "neug" else None)})
        if system == "neug":
            self.runtime.update({"fill_threads": self.fill_threads,
                                 "fill_maintainers": not self.config.get("neug_skip_fill_maintainers", False)})
        return self

    def __exit__(self, *exc):
        # Closing a Bolt session can drain a running query. On interruption,
        # stop our own server first so cancellation cannot wait for that query.
        if exc[0] is not None and self.system == "neo4j" and self.process is not None:
            self.helper.rw.stop_process(self.process)
        return self.stack.__exit__(*exc)

    def close_neug(self):
        # Destroy native connection wrappers while their database is still live.
        conn, self.conn = self.conn, None
        if conn is not None:
            self.helper.close_if_possible(conn)
        if self.db is not None:
            self.db._connections.clear()
        del conn
        gc.collect()
        db, self.db = self.db, None
        if db is not None:
            self.helper.close_if_possible(db)
        del db
        gc.collect()

    def warm_store(self, output):
        """Untimed Neo4j store warm-up, same on both sides, so the first queries
        do not read a cold SF10 store from disk. Store files are pre-read into the
        OS cache, then APOC loads nodes, relationships and properties into the
        page cache. Recorded in store-warmup.json, outside all query timing."""
        if self.system != "neo4j":
            return
        started = time.perf_counter()
        for f in sorted(self.db_path.rglob("*")):
            if f.is_file():
                with f.open("rb") as handle:
                    while handle.read(1 << 24):
                        pass
        preread = time.perf_counter() - started
        print(f"neo4j/{self.workload}/{self.side}: store warm-up started", flush=True)
        seconds, rows = self.execute("CALL apoc.warmup.run(true, true, true)", {}, timed=False)
        (output / "store-warmup.json").write_text(json.dumps(
            {"os_preread_seconds": preread, "apoc_warmup_seconds": seconds, "apoc_result": rows}, indent=2) + "\n")
        print(f"neo4j/{self.workload}/{self.side}: store warm-up {preread:.1f}s + {seconds:.1f}s", flush=True)

    def execute(self, query, params, *, timed=True, targets=None):
        # Preparation, parameter conversion, setup, output checking and JSON
        # writing occur outside this timer. All results are consumed inside it.
        if self.system == "kuzu":
            query, params = self.helper.rw.render_path_bounds(query, params)
        start = time.perf_counter()
        if self.system == "neo4j":
            from neo4j import Query
            if timed:
                query = "CYPHER runtime=slotted\n" + re.sub(r"^CYPHER[^\n]*\n", "", query, flags=re.I)
            # Each statement is its own auto-commit transaction. Part1 also
            # closes the session after consuming the complete result, so GDS
            # projection references cannot span parameter sets.
            session = (self.driver.session(database="neo4j") if self.config.get("isolated_query_sessions")
                       else contextlib.nullcontext(self.conn))
            with session as connection:
                result = connection.run(Query(query, timeout=self.config.get("timeout_seconds", 1800)), params)
                rows = [list(record.values()) for record in result]
                summary = result.consume()
            if query.lstrip().upper().startswith("EXPLAIN "):
                return time.perf_counter() - start, safe([summary.plan])
        elif self.system == "kuzu":
            result = self.conn.execute(query, params)
            rows = kuzu_rows(result)
        else:
            self.conn.threads = self.config.get("neug_query_threads", 1) if timed else self.fill_threads
            result = self.helper.execute_with_rewrite_targets(
                self.conn, query, params, "read" if timed or self.side == "baseline" else "update", targets)
            rows = self.helper.materialize_rows(result, 0)
        elapsed = time.perf_counter() - start
        return elapsed, canonical(rows)

    def setup(self, source, params=None):
        if self.side != "optimized":
            raise ValueError("setup on baseline is forbidden")
        text = sql(source)
        if params is None:
            params = decode_parameters(source.get("bindings", {}))
        # Setup files contain prose comments with semicolons. The historical
        # NeuG splitter treats those semicolons as statement boundaries.
        if self.system == "neug":
            text = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("//"))
        split = self.helper.split_cypher_statements if self.system == "neug" else self.helper.strip_semicolon_statements
        if self.system == "kuzu":
            self.conn.set_max_threads_for_exec(self.config.get("kuzu_build_threads", self.config.get("kuzu_threads", 1)))
        try:
            self._setup_statements(split(text), params, source)
        finally:
            if self.system == "kuzu":
                self.conn.set_max_threads_for_exec(self.config.get("kuzu_threads", 1))

    def _setup_statements(self, statements, params, source):
        for statement in statements:
            if self.system == "kuzu":
                # Avoid issuing DROP IF EXISTS for absent tables on Kuzu 0.10.
                drop = re.fullmatch(r"(?is)\s*DROP\s+TABLE\s+IF\s+EXISTS\s+(\w+)\s*", statement)
                if drop:
                    if drop[1] in self.schema:
                        kuzu_rows(self.conn.execute(f"DROP TABLE {drop[1]}"))
                        del self.schema[drop[1]]
                    continue
                _, result, _ = self.helper.execute_materialization_statement(self.conn, statement, 0, self.schema, params or {})
                if result is not None:
                    result.close()
                created = re.match(r"(?is)\s*CREATE\s+(?:NODE|REL)\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(\w+)", statement)
                if created:
                    info = self.conn.execute(f"CALL table_info('{created[1]}') RETURN *")
                    self.schema[created[1]] = {r[1] for r in kuzu_rows(info)}
            else:
                # BI3 and BI10 share one byte-identical FILL PERSON(countryName)
                # definition ("build once per database"). NeuG develop >= 80d2bdf4
                # rejects re-filling an owned target, so an identical FILL
                # statement already executed in this setup session is skipped
                # and logged instead of re-run.
                fill = re.match(r"(?is)\s*FILL\s+(.+?)\s+FROM\b", statement) if self.system == "neug" else None
                if fill:
                    key = " ".join(statement.split())
                    done = self.__dict__.setdefault("_fills_done", set())
                    if key in done:
                        print(f"neug/{self.workload}/setup: identical FILL already built; skipped: {key[:80]}", flush=True)
                        emit(self.output / "duplicate-fill-skips.jsonl", {"statement": key, "source": source.get("path")})
                        continue
                names = set(re.findall(r"\$([A-Za-z_]\w*)", statement))
                seconds, _ = self.execute(statement, {k: v for k, v in (params or {}).items() if k in names}, timed=False)
                if fill:
                    done.add(key)
                    emit(self.output / "index-build.jsonl", {
                        "source": source.get("path"), "source_sha256": source.get("sha256"),
                        "target": " ".join(fill[1].split()), "seconds": seconds,
                        "parameters": source.get("group_parameters"), "status": "PASS"})


def prepare_case(engine, query, case, side):
    source = query["engines"][engine.system][side]
    text = sql(source)
    params, display = decode_parameters(case["bindings"]), decode(case["display"])
    if engine.system == "neug":
        text = render_neug(engine, query, source, case)
    needed = set(re.findall(r"\$([A-Za-z_]\w*)", text))
    return text, {key: value for key, value in params.items() if key in needed}


def parameter_setup(engine, query, case):
    entry = query["engines"][engine.system]
    source = dict(entry["parameter_setup"])
    source["text"] = sql(source)
    if engine.system == "neug":
        source["text"] = render_neug(engine, query, source, case)
        clear = engine.helper.drop_parameter_indexes(engine.conn, source["text"])
        if clear["errors"]:
            raise RuntimeError(str(clear))
    source["sha256"] = digest(source["text"].encode())
    source["group_parameters"] = case["raw"]
    engine._fills_done = set()  # the duplicate-FILL skip applies within one setup scope only
    engine.setup(source, decode_parameters(case["bindings"]))
    for post in entry.get("parameter_post_setup", []):
        engine.setup(post, decode_parameters(case["bindings"]))
    return source


def recover_groups(output, queries, system, runtime):
    """Keep complete groups from a previous process; never stitch repeats."""
    path = output / "samples.jsonl"
    if not path.exists():
        return set()
    old_runtime = json.loads((output / "runtime.json").read_text())
    if runtime_identity(old_runtime) != runtime_identity(runtime):
        previous, current = runtime_identity(old_runtime), runtime_identity(runtime)
        old_runner, new_runner = previous.pop("runner_sha256", None), current.pop("runner_sha256", None)
        if previous != current or not old_runner or not new_runner:
            raise ValueError("resume engine/resources/data identity differs")
        (output / "resume-runner-change.json").write_text(json.dumps({
            "previous": old_runner, "current": new_runner,
            "reason": "runner changed to reuse verified shared FILL catalog on resume"}, indent=2) + "\n")
    groups = {}
    lines = path.read_text().splitlines()
    for index, line in enumerate(lines):
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            if index == len(lines) - 1:
                break
            raise
        groups.setdefault((row["query"], row["parameter"]), []).append(row)
    expected = {("warmup", 1)} | {("performance", i) for i in range(1, PERFORMANCE_ROUNDS + 1)}
    cases = {(q["query"], p): case for q in queries
             for p, case in enumerate(q["engines"][system]["cases"], 1)}
    complete, kept = set(), []
    for key, rows in groups.items():
        if key not in cases:
            raise ValueError("unexpected parameter group in resume samples")
        if (len(rows) == len(expected) and {(r["phase"], r["iteration"]) for r in rows} == expected
                and len({r.get("group_session") for r in rows}) == 1
                and all(r["parameters"] == cases[key]["raw"] and math.isfinite(r["seconds"])
                        and r["seconds"] > 0 for r in rows)):
            complete.add(key)
            kept.extend(rows)
    if len(kept) != sum(len(rows) for rows in groups.values()) or len(lines) != len(kept):
        archive = output / ("samples-interrupted-" + uuid.uuid4().hex + ".jsonl")
        shutil.copy2(path, archive)
    temporary = path.with_suffix(".recovering")
    temporary.write_text("".join(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n" for row in kept))
    temporary.replace(path)
    return complete


def fill_targets(source):
    text = sql(source)
    return set(re.findall(r"(?im)^\s*FILL\s+(.+?)\s+FROM\s*\(", text))


def reuse_shared_setup(engine, output, setup_count):
    """Keep completed shared FILLs across a resume if their live catalog persists."""
    if engine.system != "neug" or not (output / "readiness.json").is_file():
        return False
    ready = json.loads((output / "readiness.json").read_text())
    if ready.get("status") != "PASS" or ready.get("all_setup_files_completed") != setup_count:
        return False
    plans = ready.get("query_plans", [])
    if len(plans) != 1 or plans[0].get("check") != "live FILL catalog":
        return False
    expected = {tuple(row) for row in plans[0]["indexes"]}
    _, current = engine.execute("CALL show_indexes() RETURN *", {}, timed=False)
    if not expected <= {tuple(row) for row in current}:
        raise ValueError("shared FILL catalog changed since completed setup; restore the database before resuming")
    return True


def measure(engine, queries, setup, output):
    complete = recover_groups(output, queries, engine.system, engine.runtime)
    shared_ready = engine.side == "optimized" and reuse_shared_setup(engine, output, len(setup))
    if engine.side == "optimized" and not shared_ready:
        if engine.system == "neug":
            clear = engine.helper.drop_all_indexes(engine.conn)
            if clear["errors"]:
                raise RuntimeError(str(clear))
            (output / "catalog-reset.json").write_text(json.dumps(clear, indent=2) + "\n")
        built_targets = set()
        for source in setup:
            if engine.system == "neug":
                targets = fill_targets(source)
                overlap = targets & built_targets
                if overlap:
                    if overlap != targets:
                        raise ValueError(f"partly repeated setup targets in {source['path']}: {sorted(overlap)}")
                    emit(output / "duplicate-setup-skips.jsonl", {
                        "path": source["path"], "sha256": source["sha256"],
                        "targets": sorted(targets), "reason": "shared targets already built"})
                    print(f"neug/{engine.workload}/setup: shared {source['path']} skipped", flush=True)
                    continue
            print(f"{engine.system}/{engine.workload}/setup: {source['path']} started", flush=True)
            started = time.perf_counter()
            engine.setup(source)
            emit(output / "setup.jsonl", {"path": source["path"], "sha256": source["sha256"],
                 "seconds": time.perf_counter() - started, "status": "PASS"})
            if engine.system == "neug":
                built_targets.update(targets)
            print(f"{engine.system}/{engine.workload}/setup: {source['path']} complete", flush=True)
        post_setup = []
        if engine.system == "kuzu" and engine.workload == "hetionet":
            # SET leaves prefix properties in Kuzu's update storage. Flush the
            # complete catalog so timed scans read the materialized columns.
            # This is index preparation, outside warmups and query timing.
            engine.execute("CHECKPOINT", {}, timed=False)
            post_setup.append("CHECKPOINT")
        plans = []
        if engine.system == "neug":
            # This compiler does not support EXPLAIN through its execution API.
            # Inspect the live registry without adding an unreported warmup.
            _, catalog = engine.execute("CALL show_indexes() RETURN *", {}, timed=False)
            plans.append({"check": "live FILL catalog", "indexes": catalog})
        for query in queries:
            entry = query["engines"][engine.system]
            if engine.system == "neug" or entry.get("parameter_setup"):
                continue
            text, params = prepare_case(engine, query, entry["cases"][0], engine.side)
            _, rows = engine.execute("EXPLAIN " + text, params, timed=False,
                                     targets=entry.get("rewrite_targets"))
            plans.append({"query": query["query"], "plan": rows})
        (output / "readiness.json").write_text(json.dumps({
            "all_setup_files_completed": len(setup), "status": "PASS",
            "post_setup_statements": post_setup,
            "query_plans": plans, "parameter_dependent": "rebuilt once per parameter group before its warmup and measurements"}, indent=2) + "\n")
    elif shared_ready:
        (output / "shared-setup-reuse.json").write_text(json.dumps({
            "status": "PASS", "reason": "completed shared catalog verified against live indexes",
            "completed_setup_files": len(setup)}, indent=2) + "\n")
    engine.warm_store(output)
    (output / "runtime.json").write_text(json.dumps(engine.runtime, indent=2) + "\n")
    for query in queries:
        entry = query["engines"][engine.system]
        cases = entry["cases"]
        for parameter, case in enumerate(cases, 1):
            text, params = prepare_case(engine, query, case, engine.side)
            if (query["query"], parameter) in complete:
                print(f"{engine.system}/{engine.workload}/{engine.side}/{query['query']}: p{parameter} reused complete group", flush=True)
                continue
            group_session = uuid.uuid4().hex
            if engine.side == "optimized" and entry.get("parameter_setup"):
                started = time.perf_counter()
                source = parameter_setup(engine, query, case)
                emit(output / "parameter-setup.jsonl", {"query": query["query"],
                     "parameter": parameter, "seconds": time.perf_counter() - started,
                     "setup_sha256": source["sha256"], "group_session": group_session, "status": "PASS"})
                if engine.system != "neug":
                    engine.execute("EXPLAIN " + text, params, timed=False, targets=entry.get("rewrite_targets"))
            for phase, rounds in (("warmup", 1), ("performance", PERFORMANCE_ROUNDS)):
                for iteration in range(1, rounds + 1):
                    print(f"{engine.system}/{engine.workload}/{engine.side}/{query['query']}: "
                          f"p{parameter} {phase} {iteration} started", flush=True)
                    seconds, rows = engine.execute(text, params, targets=entry.get("rewrite_targets"))
                    emit(output / "samples.jsonl", {"query": query["query"], "phase": phase,
                         "iteration": iteration, "parameter": parameter, "seconds": seconds,
                         "group_session": group_session,
                         "parameters": case["raw"], "rows": rows})
                    print(f"{engine.system}/{engine.workload}/{engine.side}/{query['query']}: "
                          f"p{parameter} {phase} {iteration} {seconds:.3f}s", flush=True)
        print(f"{engine.system}/{engine.workload}/{engine.side}/{query['query']}: complete", flush=True)


def validate_pair(base, opt, queries, system):
    def read(path):
        return [json.loads(line) for line in (path / "samples.jsonl").read_text().splitlines()]
    sides = {"baseline": read(base), "optimized": read(opt)}
    names = {q["query"] for q in queries}
    if any(r["query"] not in names for samples in sides.values() for r in samples):
        raise ValueError("unexpected query in sample file")
    result = []
    for query in queries:
        name = query["query"]
        count = len(query["engines"][system]["cases"])
        expected = {(phase, i, p) for phase, n in (("warmup", 1), ("performance", PERFORMANCE_ROUNDS))
                    for i in range(1, n + 1) for p in range(1, count + 1)}
        selected = {}
        for side, samples in sides.items():
            rows = [r for r in samples if r["query"] == name]
            identities = [(r["phase"], r["iteration"], r["parameter"]) for r in rows]
            if len(identities) != len(expected) or set(identities) != expected:
                raise ValueError(f"{system}/{name}/{side}: incomplete or duplicate samples")
            if any(not math.isfinite(r["seconds"]) or r["seconds"] <= 0 for r in rows):
                raise ValueError(f"{system}/{name}/{side}: invalid duration")
            for parameter in range(1, count + 1):
                sessions = {r.get("group_session") for r in rows if r["parameter"] == parameter}
                if len(sessions) != 1:
                    raise ValueError(f"{system}/{name}/{side}: mixed parameter-group sessions")
            selected[side] = rows
        reference = {r["parameter"]: r for r in selected["baseline"] if r["phase"] == "warmup"}
        for side, rows in selected.items():
            for row in rows:
                ref = reference[row["parameter"]]
                case = query["engines"][system]["cases"][row["parameter"] - 1]
                if row["parameters"] != case["raw"] or row["parameters"] != ref["parameters"] or not equal(
                    comparable(name, row["rows"]), comparable(name, ref["rows"])
                ):
                    raise ValueError(f"{system}/{name}/{side}/p{row['parameter']}: output/parameter mismatch")
        means = {side: statistics.mean(r["seconds"] for r in rows if r["phase"] == "performance")
                 for side, rows in selected.items()}
        result.append({"workload": query["panel_workload"], "query": name, "engine": system,
                       "baseline_seconds": means["baseline"], "optimized_seconds": means["optimized"],
                       "speedup": means["baseline"] / means["optimized"], "correctness": "PASS"})
    return result


def validate_optimized_only(opt, queries, system):
    samples = [json.loads(line) for line in (opt / "samples.jsonl").read_text().splitlines()]
    result = []
    for query in queries:
        name = query["query"]
        cases = query["engines"][system]["cases"]
        rows = [row for row in samples if row["query"] == name]
        expected = {(p, phase, iteration) for p in range(1, len(cases) + 1)
                    for phase, count in (("warmup", 1), ("performance", PERFORMANCE_ROUNDS))
                    for iteration in range(1, count + 1)}
        keys = [(row["parameter"], row["phase"], row["iteration"]) for row in rows]
        if len(keys) != len(expected) or set(keys) != expected:
            raise ValueError(f"{system}/{name}/optimized: incomplete or duplicate samples")
        for parameter, case in enumerate(cases, 1):
            group = [row for row in rows if row["parameter"] == parameter]
            if len({row.get("group_session") for row in group}) != 1:
                raise ValueError(f"{system}/{name}/p{parameter}: mixed sessions")
            reference = comparable(name, group[0]["rows"])
            for row in group:
                if (row["parameters"] != case["raw"] or not math.isfinite(row["seconds"])
                        or row["seconds"] <= 0 or not equal(comparable(name, row["rows"]), reference)):
                    raise ValueError(f"{system}/{name}/p{parameter}: parameter/output/timing mismatch")
        result.append({"workload": query["panel_workload"], "query": name, "engine": system,
                       "baseline_seconds": "", "optimized_seconds": statistics.mean(
                           row["seconds"] for row in rows if row["phase"] == "performance"),
                       "speedup": "", "correctness": "REPETITION_PASS",
                       "baseline_comparison": "NOT_RUN"})
    if any(row["query"] not in {query["query"] for query in queries} for row in samples):
        raise ValueError("unexpected optimized query in sample file")
    return result


def validate_baseline_only(base, queries, system):
    samples = [json.loads(line) for line in (base / "samples.jsonl").read_text().splitlines()]
    result = []
    for query in queries:
        name = query["query"]
        cases = query["engines"][system]["cases"]
        rows = [row for row in samples if row["query"] == name]
        expected = {(p, phase, iteration) for p in range(1, len(cases) + 1)
                    for phase, count in (("warmup", 1), ("performance", PERFORMANCE_ROUNDS))
                    for iteration in range(1, count + 1)}
        keys = [(row["parameter"], row["phase"], row["iteration"]) for row in rows]
        if len(keys) != len(expected) or set(keys) != expected:
            raise ValueError(f"{system}/{name}/baseline: incomplete or duplicate samples")
        for parameter, case in enumerate(cases, 1):
            group = [row for row in rows if row["parameter"] == parameter]
            if len({row.get("group_session") for row in group}) != 1:
                raise ValueError(f"{system}/{name}/p{parameter}: mixed sessions")
            reference = comparable(name, group[0]["rows"])
            for row in group:
                if (row["parameters"] != case["raw"] or not math.isfinite(row["seconds"])
                        or row["seconds"] <= 0 or not equal(comparable(name, row["rows"]), reference)):
                    raise ValueError(f"{system}/{name}/p{parameter}: parameter/output/timing mismatch")
        result.append({"workload": query["panel_workload"], "query": name, "engine": system,
                       "baseline_seconds": statistics.mean(
                           row["seconds"] for row in rows if row["phase"] == "performance"),
                       "optimized_seconds": "", "speedup": "", "correctness": "REPETITION_PASS",
                       "optimized_comparison": "NOT_RUN"})
    if any(row["query"] not in {query["query"] for query in queries} for row in samples):
        raise ValueError("unexpected baseline query in sample file")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, default=ROOT / "experiments/exp-1/manifest.json")
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--systems", default=",".join(SYSTEMS))
    parser.add_argument("--workloads", help="comma-separated workloads; defaults to all workloads in the manifest")
    parser.add_argument("--reuse-baseline", type=Path,
                        help="reuse complete baseline samples from a matching run on the same databases")
    parser.add_argument("--optimized-only", action="store_true",
                        help="measure only NeuG optimized; report repetition consistency without speedup")
    parser.add_argument("--baseline-only", action="store_true",
                        help="measure only NeuG baseline; report repetition consistency without speedup")
    parser.add_argument("--resume", action="store_true", help="resume complete parameter groups in results_root; incomplete groups restart")
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--plan", action="store_true")
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--run", action="store_true")
    args = parser.parse_args()
    manifest = json.loads(args.manifest.read_text())
    if tomllib is None:
        raise RuntimeError("TOML configuration requires Python 3.11+ or tomli")
    config = tomllib.loads(args.config.read_text())
    if manifest.get("experiment") == "Exp-1: Query Speedup" and not config.get("neug_require_prepared_build"):
        raise ValueError("Exp1 Part1 requires the prepared NeuG build and shared machine resources")
    validate_part1_resources(config)
    parameter_hashes = validated_parameter_sources(manifest)
    systems = args.systems.split(",")
    systems.sort(key=lambda system: system == "kuzu")
    workloads = args.workloads.split(",") if args.workloads is not None else list(manifest["dataset_counts"])
    if (not set(systems) <= set(SYSTEMS) or not set(workloads) <= set(manifest["dataset_counts"])
            or len(set(systems)) != len(systems) or len(set(workloads)) != len(workloads)):
        raise ValueError("unknown or duplicate system/workload")
    if args.optimized_only and (systems != ["neug"] or args.reuse_baseline):
        parser.error("--optimized-only requires --systems neug and cannot reuse baseline")
    if args.baseline_only and (systems != ["neug"] or args.reuse_baseline or args.optimized_only):
        parser.error("--baseline-only requires --systems neug, no baseline reuse, and no --optimized-only")
    if "neug" in systems:
        build = manifest["neug_build"]
        if "patch" in build and digest((ROOT / build["patch"]).read_bytes()) != build["patch_sha256"]:
            raise ValueError("NeuG source patch changed")
        if config.get("neug_require_prepared_build") and (args.run or args.worker):
            validate_prepared_neug(config, build)
    # Validate every input before any database is opened or output is created.
    for workload in workloads:
        queries = [q for q in manifest["queries"] if q["workload"] == workload]
        for system in systems:
            for source in manifest["setup"][system][workload]:
                sql(source)
            queries = selected_queries(manifest, system, workload)
            for query in queries:
                entry = query["engines"][system]
                for side in ("baseline", "optimized"):
                    sql(entry[side])
                if entry.get("parameter_setup"):
                    sql(entry["parameter_setup"])
                for source in entry.get("parameter_post_setup", []):
                    sql(source)
            base, opt = [database(config, system, workload, side) for side in ("baseline", "optimized")]
            if base == opt:
                raise ValueError("baseline and optimized must be separate databases")
            if not args.plan and not args.baseline_only and not opt.is_dir():
                raise ValueError(f"missing optimized database: {opt}")
            if not args.plan and not args.optimized_only and not base.is_dir():
                raise ValueError(f"missing baseline database: {base}")
            print(f"{system}/{workload}: {len(queries)} queries; {len(manifest['setup'][system][workload])} full-workload setup files; {base} -> {opt}")
    if args.plan or args.check:
        print("input validation: PASS" + (" (database paths only; no setup executed)" if args.check else ""))
        return 0
    output = Path(config["paths"]["results_root"]).expanduser().resolve()
    if not args.worker:
        # Separate native runtimes also release all engine memory between systems.
        selection = {"systems": systems, "workloads": workloads, "optimized_only": args.optimized_only}
        if args.baseline_only:
            selection["baseline_only"] = True
        if args.resume:
            previous = json.loads((output / "run.json").read_text())
            if (previous["manifest_sha256"] != digest(args.manifest.read_bytes())
                    or previous["config"] != config
                    or previous.get("parameter_sources") != parameter_hashes
                    or previous.get("selection") != selection):
                raise ValueError("resume manifest/config/selection differs")
        else:
            output.mkdir(parents=True, exist_ok=False)
        # Workers consume the exact SQL validated before this run, even while
        # unrelated workloads are being edited in the repository.
        for workload in workloads:
            for system in systems:
                sources = list(manifest["setup"][system][workload])
                for query in manifest["queries"]:
                    if query["workload"] == workload and system in query["engines"]:
                        entry = query["engines"][system]
                        sources.extend(entry[side] for side in ("baseline", "optimized"))
                        if entry.get("parameter_setup"):
                            sources.append(entry["parameter_setup"])
                        sources.extend(entry.get("parameter_post_setup", []))
                for source in sources:
                    source["text"] = sql(source)
        frozen_manifest = output / "manifest.json"
        frozen_manifest.write_text(json.dumps(manifest, indent=2) + "\n")
        (output / "run.json").write_text(json.dumps({"manifest_sha256": digest(args.manifest.read_bytes()),
            "parameter_sources": parameter_hashes,
            "baseline_identities": {s: {w: baseline_identity(manifest, s, w) for w in workloads} for s in systems},
            "selection": selection,
            "config": config, "platform": platform.platform(), "python": sys.version,
            "protocol": PROTOCOL + " per manifest parameter group"}, indent=2) + "\n")
        combined = []
        for system in systems:
            command = [sys.executable, "-u", str(Path(__file__).resolve()), "--manifest", str(frozen_manifest),
                       "--config", str(args.config.resolve()), "--systems", system,
                       "--workloads", ",".join(workloads), "--run", "--worker"]
            if args.resume:
                command.append("--resume")
            if args.optimized_only:
                command.append("--optimized-only")
            if args.baseline_only:
                command.append("--baseline-only")
            if args.reuse_baseline:
                command.extend(["--reuse-baseline", str(args.reuse_baseline.resolve())])
            subprocess.run(command, check=True)
            if validated_parameter_sources(manifest) != parameter_hashes:
                raise ValueError("parameter sources changed during the Part1 run")
            with (output / system / "query-times.csv").open(newline="") as handle:
                combined.extend(csv.DictReader(handle))
        with (output / "query-times.csv").open("w", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(combined[0]), lineterminator="\n")
            writer.writeheader()
            writer.writerows(combined)
        mode = ("optimized queries" if args.optimized_only else
                "baseline queries" if args.baseline_only else "query pairs")
        print(f"PASS: {len(combined)} {mode}; {output / 'query-times.csv'}")
        return 0
    if len(systems) != 1 or not (output / "run.json").is_file():
        raise ValueError("worker requires a newly initialized parent run")
    if json.loads((output / "run.json").read_text()).get("parameter_sources") != parameter_hashes:
        raise ValueError("parameter sources changed since the Part1 run began")
    if "neug" in systems:
        # The existing binding loader may re-exec Python to set shared-library
        # search paths. Do this before creating any run directory or samples.
        paths = config["paths"]
        engine_root = str(Path(paths["neug_root"]).expanduser())
        config["neug_source"] = (
            validate_prepared_neug(config, manifest["neug_build"])
            if config.get("neug_require_prepared_build") else
            validate_neug_source(manifest["neug_build"], engine_root,
                                 allow_local_patches=config.get("neug_allow_local_patches", False)))
        if config.get("neug_allow_local_patches", False) and "develop_commit" in config["neug_source"]:
            patch = subprocess.check_output(["git", "-C", engine_root, "diff", "--binary",
                                             config["neug_source"]["develop_commit"], "--", "include", "src", "tools"], text=True)
            (output / "neug-source.patch").write_text(patch)
        os.environ["NEUG_ROOT"] = str(Path(paths["neug_root"]).expanduser())
        os.environ["NEUG_BUILD_DIR"] = str(Path(paths["neug_build_dir"]).expanduser())
        module("speedup_neug", "NeuG/scripts/benchmark/run_workload.py").ensure_local_neug_runtime()
    all_rows = []
    for workload in workloads:
        queries = [q for q in manifest["queries"] if q["workload"] == workload]
        for system in systems:
            queries = selected_queries(manifest, system, workload)
            if not queries:
                continue
            sides = (("baseline",) if args.baseline_only
                     else ("optimized",) if args.optimized_only else ("baseline", "optimized"))
            for side in sides:
                path = output / system / workload / side
                path.mkdir(parents=True, exist_ok=args.resume)
                with Engine(system, workload, side, config, path) as engine:
                    if side == "baseline" or args.optimized_only:
                        if system == "neug":
                            _, catalog = engine.execute("CALL show_indexes() RETURN *", {}, timed=False)
                            if any(str(value).lower().startswith("fill_") for row in catalog for value in row):
                                raise ValueError(f"{side} contains FILL indexes before setup; use a clean database")
                        _, vertices = engine.execute("MATCH (n) RETURN count(n)", {}, timed=False)
                        _, edges = engine.execute("MATCH ()-[r]->() RETURN count(r)", {}, timed=False)
                        actual = [vertices[0][0], edges[0][0]]
                        if actual != manifest["dataset_counts"][workload]:
                            raise ValueError(f"{system}/{workload}: graph size mismatch: {actual}")
                        engine.runtime["dataset_counts"] = actual
                    if side == "baseline" and args.reuse_baseline:
                        previous = json.loads((args.reuse_baseline / "run.json").read_text())
                        if previous.get("baseline_identities", {}).get(system, {}).get(workload) != baseline_identity(manifest, system, workload):
                            raise ValueError("baseline queries/parameters/protocol differ; cannot reuse")
                        previous_config = previous["config"]
                        for key in ("database_root", "neo4j_home", "java_home", "plugin_dirs", "neug_root", "neug_build_dir"):
                            if previous_config["paths"].get(key) != config["paths"].get(key):
                                raise ValueError(f"baseline configuration differs: {key}")
                        old = args.reuse_baseline / system / workload / side
                        old_runtime = json.loads((old / "runtime.json").read_text())
                        if runtime_identity(old_runtime) != runtime_identity(engine.runtime):
                            raise ValueError("baseline engine/resources/data identity differs; cannot reuse")
                        validate_pair(old, old, queries, system)
                        for filename in ("samples.jsonl", "runtime.json"):
                            shutil.copy2(old / filename, path / filename)
                        (path / "reuse.json").write_text(json.dumps({"source": str(old),
                            "samples_sha256": digest((old / "samples.jsonl").read_bytes()),
                            "status": "PASS"}, indent=2) + "\n")
                    else:
                        measure(engine, queries, manifest["setup"][system][workload], path)
            paired = (validate_optimized_only(output / system / workload / "optimized", queries, system)
                      if args.optimized_only else
                      validate_baseline_only(output / system / workload / "baseline", queries, system)
                      if args.baseline_only else
                      validate_pair(output / system / workload / "baseline",
                                    output / system / workload / "optimized", queries, system))
            all_rows.extend(paired)
            (output / system / workload / "acceptance.json").write_text(json.dumps(paired, indent=2) + "\n")
    with (output / systems[0] / "query-times.csv").open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(all_rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(all_rows)
    mode = ("optimized queries" if args.optimized_only else
            "baseline queries" if args.baseline_only else "query pairs")
    print(f"PASS: {len(all_rows)} {mode}; {output / systems[0] / 'query-times.csv'}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"FAILED: {exc}", file=sys.stderr)
        raise SystemExit(1)
