"""One bounded import/validation/copy stage; invoked by prepare_databases.py."""
from __future__ import annotations

import argparse
import contextlib
import importlib.util
import json
import os
import signal
import socket
import subprocess
import sys
import time
import uuid
from pathlib import Path

from import_common import REPO, configs, digest, now, read, save
from import_sources import normalize
from import_storage import assert_idle, copy_database, independent_inodes, relocate_neo4j


def module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    result = importlib.util.module_from_spec(spec)
    sys.modules[name] = result
    spec.loader.exec_module(result)
    return result


def neo4j_mappings(workload):
    sys.path.insert(0, str(REPO / "Neo4j/scripts/import"))
    tool = module(f"source_neo4j_{workload}", REPO / f"Neo4j/scripts/import/import_{workload}.py")
    if workload == "finbench":
        relations = {Path(k).stem: v["type"] for k, v in tool.REL_FILES.items()}
        properties = {v[1] for item in tool.NODE_FILES.values() for v in item["columns"]}
        properties |= {v[1] for item in tool.REL_FILES.values() for v in item["columns"] if not v[1].startswith(":")}
    else:
        relations = {Path(k).stem: v for k, v in tool.REL_FILES.items()}
        properties = {"id"}
    return relations, properties


@contextlib.contextmanager
def neo4j_server(job, path: Path, writable=False):
    from neo4j import GraphDatabase

    settings = job["config"]["engines"]["neo4j"]
    out = Path(job["stage_dir"])
    out.mkdir(parents=True, exist_ok=True)
    port = settings["port"]
    with socket.socket() as probe:
        if probe.connect_ex(("127.0.0.1", port)) == 0:
            raise RuntimeError(f"Neo4j validation port {port} is already in use")
    # HDD-friendly cold-open preparation. This is not query timing; both pre-read
    # and server execute inside the same bounded worker.
    if not writable and job["dataset"]["workload"] == "lsqb":
        count = 0
        print("Pre-reading Neo4j LSQB store", flush=True)
        for file in sorted((path / "data/databases/neo4j").rglob("*")):
            if file.is_file():
                with file.open("rb") as stream:
                    for block in iter(lambda: stream.read(8 * 1024**2), b""):
                        count += len(block)
        print(f"Pre-read {count} bytes", flush=True)
    conf = out / "conf"
    conf.mkdir(exist_ok=True)
    lines = [
        f"server.directories.data={path / 'data'}",
        f"server.directories.logs={out / 'logs'}",
        f"server.directories.run={out / 'run'}",
        f"server.directories.plugins={out / 'plugins'}",
        f"server.memory.heap.initial_size={settings['heap_gib']}G",
        f"server.memory.heap.max_size={settings['heap_gib']}G",
        f"server.memory.pagecache.size={settings['pagecache_gib']}G",
        "dbms.memory.transaction.total.max=2G",
        "server.default_listen_address=127.0.0.1",
        f"server.bolt.listen_address=127.0.0.1:{port}",
        "server.http.enabled=false", "dbms.security.auth_enabled=false",
        "db.filewatcher.enabled=false", "initial.dbms.default_database=neo4j",
        "server.jvm.additional=--add-opens=java.base/java.nio=ALL-UNNAMED",
        f"server.databases.default_to_read_only={'false' if writable else 'true'}",
    ]
    for name in ("logs", "run", "plugins"):
        (out / name).mkdir(exist_ok=True)
    (conf / "neo4j.conf").write_text("\n".join(lines) + "\n")
    env = {**os.environ, "NEO4J_CONF": str(conf), "JAVA_HOME": settings["java_home"]}
    driver = GraphDatabase.driver(f"bolt://127.0.0.1:{port}", auth=None, connection_timeout=5, max_transaction_retry_time=5)
    process = None
    with (out / "server.log").open("a") as log:
        try:
            process = subprocess.Popen([str(Path(settings["home"]) / "bin/neo4j"), "console"], env=env, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
            deadline = time.monotonic() + 120
            while True:
                if process.poll() is not None:
                    raise RuntimeError(f"Neo4j startup failed; see {out / 'server.log'}")
                try:
                    with driver.session(database="neo4j") as session:
                        session.run("RETURN 1").consume()
                    break
                except Exception:
                    if time.monotonic() >= deadline:
                        raise RuntimeError(f"Neo4j startup timed out; see {out / 'server.log'}")
                    time.sleep(1)
            with driver.session(database="neo4j") as session:
                yield lambda query: [list(row.values()) for row in session.run(query)]
        finally:
            driver.close()
            if process is not None:
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                    process.wait(timeout=30)
                except ProcessLookupError:
                    pass
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait()
                # The console launcher can exit before the server child.
                deadline = time.monotonic() + 30
                while time.monotonic() < deadline:
                    try:
                        os.killpg(process.pid, 0)
                    except ProcessLookupError:
                        break
                    time.sleep(0.1)
                else:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass


@contextlib.contextmanager
def connection(job, path):
    engine = job["engine"]
    config = job["config"]
    threads = config["resources"]["query_threads"]
    if engine == "neo4j":
        with neo4j_server(job, path) as execute:
            version = execute("CALL dbms.components() YIELD versions RETURN versions")[0][0]
            yield execute, {"version": version, "settings": config["engines"][engine]}
        return
    if engine == "kuzu":
        import kuzu
        db = kuzu.Database(str(path), read_only=True, buffer_pool_size=config["engines"][engine]["buffer_pool_gib"] * 1024**3, max_num_threads=threads)
        conn = kuzu.Connection(db, num_threads=threads)
        def execute(query):
            result = conn.execute(query)
            rows = []
            while result.has_next():
                rows.append(result.get_next())
            return rows
        metadata = {"version": kuzu.__version__}
    else:
        import neug_py_bind
        from neug.database import Database
        root = Path(config["engines"][engine]["root"])
        binding = Path(neug_py_bind.__file__).resolve()
        if not any(parent in binding.parents for parent in (root / "build", root / "tools/python_bind")):
            raise RuntimeError(f"loaded an unexpected NeuG binding: {binding}")
        db = Database(str(path), mode="read-only", max_thread_num=threads, checkpoint_on_close=False)
        conn = db.connect()
        execute = lambda query: list(conn.execute(query, access_mode="read"))
        metadata = {"binding": str(binding), "binding_sha256": digest(binding), "library_sha256": digest(root / "build/src/libneug.so")}
    try:
        yield execute, metadata
    finally:
        conn.close()
        db.close()


def ident(name):
    return "`" + name.replace("`", "``") + "`"


def literal(value):
    """Cypher literals for integer and string primary keys, without interpolation loss."""
    if type(value) is int:
        return str(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    raise ValueError(f"unsupported primary-key type: {type(value).__name__}")


def validate(job, path: Path) -> dict:
    inventory = read(Path(job["inventory"]))
    engine = job["engine"]
    workload = job["dataset"]["workload"]
    graph = inventory["schema"]
    nodes = {t["type_name"]: t for t in graph["vertex_types"]}
    edges = {t["type_name"]: t for t in graph["edge_types"]}
    if workload == "hetionet":
        relations, allowed = {name: name for name in edges}, {"id", "identifier", "name", "kind", "metaedge"}
    else:
        relations, allowed = neo4j_mappings(workload) if engine == "neo4j" else ({name: name for name in edges}, set())
    key_for = lambda label: "id" if engine == "neo4j" else nodes[label]["primary_keys"][0]
    checks, samples = [], []
    with connection(job, path) as (execute, runtime):
        if engine == "neo4j":
            actual_properties = {r[0] for r in execute("CALL db.propertyKeys()")}
            if not actual_properties <= allowed:
                raise ValueError(f"unexpected/derived properties: {actual_properties - allowed}")
            actual_rels = {r[0] for r in execute("CALL db.relationshipTypes()")}
            required_rels = {relations[t["name"]] for t in inventory["tables"] if t["kind"] == "edge" and t["rows"] > 0}
            if not actual_rels <= set(relations.values()) or not required_rels <= actual_rels:
                raise ValueError(f"unexpected relationship types: {actual_rels}")
            indexes = execute("SHOW INDEXES YIELD name,state RETURN name,state")
            if len(indexes) < len(nodes) or any(r[1] != "ONLINE" for r in indexes):
                raise ValueError(f"base indexes are not ready: {indexes}")
            runtime.update(properties=sorted(actual_properties), indexes=indexes)
        elif engine == "kuzu":
            actual = {r[1]: [p[1] for p in execute(f"CALL table_info('{r[1]}') RETURN *")] for r in execute("CALL show_tables() RETURN *")}
            expected = {name: {p["property_name"] for p in spec.get("properties", [])} for name, spec in {**nodes, **edges}.items()}
            if set(actual) != set(expected) or any(set(actual[name]) != props for name, props in expected.items()):
                raise ValueError(f"database schema does not match clean source schema: {actual}")
            runtime["schema"] = actual
        else:
            catalog = execute("CALL show_indexes() RETURN *")
            if catalog:
                raise ValueError(f"expected a clean database, found FILL indexes: {catalog}")
            runtime["optimization_catalog"] = catalog
        for table in inventory["tables"]:
            name = table["name"]
            if table["kind"] == "vertex":
                query = f"MATCH (n:{ident(name)}) RETURN count(n)"
            else:
                query = f"MATCH (a:{ident(table['source'])})-[r:{ident(relations[name])}]->(b:{ident(table['target'])}) RETURN count(r)"
            actual = execute(query)
            if actual != [[table["rows"]]]:
                raise ValueError(f"count mismatch: {query}, expected {table['rows']}, got {actual}")
            checks.append({"query": query, "expected": table["rows"], "actual": actual[0][0]})
            print(f"COUNT_OK {len(checks)} {name}: {actual[0][0]}", flush=True)
        for query, count in (("MATCH (n) RETURN count(n)", inventory["nodes"]), ("MATCH ()-[r]->() RETURN count(r)", inventory["edges"])):
            actual = execute(query)
            if actual != [[count]]:
                raise ValueError(f"total mismatch: {query}: {actual}, expected {count}")
            checks.append({"query": query, "expected": count, "actual": actual[0][0]})
        for sample in inventory["samples"]:
            vertex = sample["kind"] == "vertex"
            if vertex:
                query = f"MATCH (n:{ident(sample['table'])}) WHERE n.{ident(key_for(sample['table']))} = {literal(sample['id'])}"
                props = [("id" if engine == "neo4j" and workload == "lsqb" else p) for p in sample["properties"]]
                prefix = "n"
            else:
                query = f"MATCH (a:{ident(sample['source'])})-[r:{ident(relations[sample['table']])}]->(b:{ident(sample['target'])}) WHERE a.{ident(key_for(sample['source']))} = {literal(sample['source_id'])} AND b.{ident(key_for(sample['target']))} = {literal(sample['target_id'])}"
                props = sample["properties"]
                prefix = "r"
            query += " RETURN " + (",".join(f"{prefix}.{ident(p)}" for p in props) if props else "count(r)")
            rows = execute(query)
            if props:
                normalized = [[normalize(value, typ, engine=engine, property_name=prop) for value, typ, prop in zip(row, sample["types"], sample["properties"])] for row in rows]
                if any(len(row) != len(props) for row in rows) or sample["expected"] not in normalized:
                    raise ValueError(f"property mismatch: {query}, expected {sample['expected']}, got {normalized}")
            else:
                normalized = rows
                if len(rows) != 1 or rows[0][0] < 1:
                    raise ValueError(f"source edge is missing: {query}")
            samples.append({"query": query, "expected": sample["expected"], "actual": normalized})
    return {"status": "passed", "database": str(path), "engine": engine, "runtime": runtime, "checks": checks, "samples": samples, "nodes": inventory["nodes"], "edges": inventory["edges"], "source_fingerprint": inventory["fingerprint"], "read_only": True, "optimization_indexes_ready": False, "performance_started": False, "finished": now()}


def import_baseline(job):
    config, engine, dataset = job["config"], job["engine"], job["dataset"]
    settings = config["engines"][engine]
    target = Path(job["target"])
    if target.exists():
        raise FileExistsError(f"refusing to overwrite baseline: {target}")
    staging = target.with_name(f".{target.name}.import-{uuid.uuid4().hex}")
    inventory = read(Path(job["inventory"]))
    source = inventory["source"]
    input_state = {}
    for item in inventory["files"]:
        path = Path(source) / item["name"]
        if digest(path) != item["sha256"]:
            raise ValueError(f"CSV changed since source inventory: {path}")
        info = path.stat()
        input_state[item["name"]] = (info.st_size, info.st_mtime_ns)
    threads = config["resources"]["threads"]
    command = [settings["python"], "-u"]
    if dataset["workload"] == "hetionet":
        command += [str(REPO / {"neo4j": "Neo4j", "kuzu": "Kuzu", "neug": "NeuG"}[engine] / "scripts/import/import_hetionet.py"), "--source", source]
        if engine == "neo4j":
            command += ["--target-dir", str(staging), "--neo4j-home", settings["home"], "--java-home", settings["java_home"], "--heap-size", f"{settings['heap_gib']}G", "--check", "--cleanup-prepared"]
        else:
            command += ["--target", str(staging), "--report", str(Path(job["stage_dir"]) / "loader-report.json")]
            if engine == "kuzu":
                command += ["--threads", str(threads), "--buffer-pool-size", str(settings["buffer_pool_gib"] * 1024**3)]
            else:
                command += ["--bulk-loader", settings["bulk_loader"], "-p", str(threads)]
    elif engine == "neo4j":
        command += [str(REPO / f"Neo4j/scripts/import/import_{dataset['workload']}.py")]
        command += ["--data-dir" if dataset["workload"] == "finbench" else "--input-dir", source, "--target-dir", str(staging), "--neo4j-home", settings["home"], "--java-home", settings["java_home"], "--heap-size", f"{settings['heap_gib']}G", "--validate-counts", "--check"]
        if dataset["workload"] == "finbench":
            command.append("--cleanup-prepared")
    elif engine == "kuzu":
        command += [str(REPO / "Kuzu/scripts/import/import_mapped_sf1.py"), dataset["workload"], "--source", source, "--target", str(staging), "--threads", str(threads), "--buffer-pool-size", str(settings["buffer_pool_gib"] * 1024**3), "--report", str(Path(job["stage_dir"]) / "loader-report.json")]
    else:
        command += [str(REPO / "NeuG/scripts/import/import_workload.py"), "--workload", f"{dataset['workload']}-sf{dataset['scale']}", "--data-dir", source, "--db-dir", str(staging), "--bulk-loader", settings["bulk_loader"], "--config-dir", str(Path(job["stage_dir"]) / "loader-configs"), "-p", str(threads), "--no-build-csr-in-mem", "--use-mmap-vector"]
    env = os.environ.copy()
    env.update(BENCHMARK_NEO4J_ADMIN_THREADS=str(threads), BENCHMARK_NEO4J_ADMIN_MAX_OFF_HEAP_MEMORY=f"{max(1, config['resources']['memory_gib'] // 3)}G")
    save(Path(job["stage_dir"]) / "loader-command.json", {"argv": command, "staging": str(staging)})
    subprocess.run(command, env=env, check=True)
    for name, before in input_state.items():
        info = (Path(source) / name).stat()
        if before != (info.st_size, info.st_mtime_ns):
            raise RuntimeError(f"CSV changed during import: {Path(source) / name}")
    if engine == "neo4j":
        if not (staging / "data/databases/neo4j").is_dir():
            raise RuntimeError("Neo4j returned success but the database store is absent")
        report = staging / "import.report"
        if report.exists() and report.stat().st_size:
            raise RuntimeError(f"Neo4j import reported rejected records: {report}")
        # Only ordinary identifier constraints belong in a new baseline.
        with neo4j_server(job, staging, writable=True) as execute:
            inventory = read(Path(job["inventory"]))
            key = "identifier" if dataset["workload"] == "hetionet" else "id"
            for node in inventory["schema"]["vertex_types"]:
                execute(f"CREATE CONSTRAINT IF NOT EXISTS FOR (n:{ident(node['type_name'])}) REQUIRE n.{ident(key)} IS UNIQUE")
            execute("CALL db.awaitIndexes(600)")
    # Validate before publication. A failed load remains a named staging tree,
    # never an apparently usable baseline.
    result = validate(job, staging)
    if target.exists():
        raise FileExistsError(target)
    staging.rename(target)
    if engine == "neo4j":
        result["configuration_relocation"] = relocate_neo4j(target)
    result.update(database=str(target), origin="imported", loader_command=command)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--job", required=True, type=Path)
    args = parser.parse_args()
    job = read(args.job)
    stage, target = job["stage"], Path(job["target"])
    Path(job["stage_dir"]).mkdir(parents=True, exist_ok=True)
    if stage == "import":
        result = import_baseline(job)
    elif stage == "validate":
        assert_idle(target)
        result = validate(job, target)
    elif stage == "copy":
        copy_database(Path(job["source"]), target, job["engine"], Path(job["result"]))
        return
    elif stage == "independence":
        result = {"status": "passed", "origin": "adopted", "initial_copy_bytes_certified": False, **independent_inodes(Path(job["source"]), target)}
    else:
        raise ValueError(stage)
    save(Path(job["result"]), result)


if __name__ == "__main__":
    main()
