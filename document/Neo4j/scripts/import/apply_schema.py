#!/usr/bin/env python3
"""Apply workload schema to an imported local Neo4j database."""

from __future__ import annotations

import argparse
import datetime as dt
import importlib.util
import json
import shlex
import sys
import time
from dataclasses import replace
from pathlib import Path


THIS_DIR = Path(__file__).resolve().parent
NEO4J_ROOT = THIS_DIR.parents[1]
RUN_WORKLOAD = NEO4J_ROOT / "scripts" / "benchmark" / "run_workload.py"
SCHEMA_FILES = {
    "bi-sf1": THIS_DIR / "schema" / "ldbc-bi.cypher",
    "finbench-sf1": THIS_DIR / "schema" / "finbench.cypher",
}


def load_run_workload_module():
    spec = importlib.util.spec_from_file_location("neo4j_schema_run_workload", RUN_WORKLOAD)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {RUN_WORKLOAD}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


rw = load_run_workload_module()


def read_statements(path: Path) -> list[str]:
    statements: list[str] = []
    current: list[str] = []
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.split("//", 1)[0].strip()
        if not line:
            continue
        current.append(line)
        if line.endswith(";"):
            statements.append(" ".join(current)[:-1].strip())
            current = []
    if current:
        raise ValueError(f"schema statement does not end with ';': {' '.join(current)}")
    return statements


def execute_and_consume(tx, statement: str) -> None:
    tx.run(statement).consume()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workload", choices=sorted(SCHEMA_FILES), required=True)
    parser.add_argument("--schema-file", type=Path, default=None)
    parser.add_argument("--db-dir", type=Path, default=None)
    parser.add_argument("--neo4j-home", type=Path, default=rw.DEFAULT_NEO4J_HOME)
    parser.add_argument("--java-home", type=Path, default=rw.DEFAULT_JAVA_HOME)
    parser.add_argument("--work-dir", type=Path, default=Path("/tmp/neo4j-schema"))
    parser.add_argument("--heap-size", default="4G")
    parser.add_argument("--pagecache-size", default="4G")
    parser.add_argument("--transaction-memory", default="3G")
    parser.add_argument("--await-seconds", type=int, default=1800)
    parser.add_argument("--json-output", type=Path, default=None)
    args = parser.parse_args()

    workload = rw.WORKLOADS[args.workload]
    workload = replace(
        workload,
        db_dir=args.db_dir or workload.db_dir,
        heap=args.heap_size,
        pagecache=args.pagecache_size,
        tx_memory=args.transaction_memory,
    )
    schema_file = args.schema_file or SCHEMA_FILES[args.workload]
    if not workload.db_dir.exists():
        parser.error(f"database directory does not exist: {workload.db_dir}")
    if not schema_file.exists():
        parser.error(f"schema file does not exist: {schema_file}")
    if args.await_seconds < 1:
        parser.error("--await-seconds must be >= 1")

    statements = read_statements(schema_file)
    process = None
    driver = None
    started_at = dt.datetime.now(dt.timezone.utc).astimezone()
    report = {
        "timestamp": started_at.isoformat(timespec="seconds"),
        "command": shlex.join([sys.executable, *sys.argv]),
        "workload": args.workload,
        "database_directory": str(workload.db_dir),
        "schema_file": str(schema_file.resolve()),
        "statement_count": len(statements),
        "statements": [],
    }
    try:
        plugin_dir = rw.prepare_plugins(workload, args.work_dir, args.neo4j_home, [])
        process, conf_dir = rw.start_neo4j(
            workload, args.work_dir, args.neo4j_home, args.java_home, plugin_dir
        )
        report["neo4j_conf"] = str(conf_dir)

        from neo4j import GraphDatabase

        driver = GraphDatabase.driver(
            f"bolt://127.0.0.1:{workload.bolt_port}", auth=None
        )
        with driver.session(database="neo4j") as session:
            versions = session.run(
                "CALL dbms.components() YIELD versions "
                "RETURN versions[0] AS neo4j"
            ).single(strict=True)
            report["neo4j_version"] = versions["neo4j"]
            for index, statement in enumerate(statements, start=1):
                started = time.monotonic()
                session.execute_write(execute_and_consume, statement)
                elapsed = round(time.monotonic() - started, 6)
                report["statements"].append(
                    {"index": index, "seconds": elapsed, "statement": statement}
                )
                print(f"[{index}/{len(statements)}] {elapsed:.6f}s {statement}", flush=True)

            await_started = time.monotonic()
            session.run(
                "CALL db.awaitIndexes($seconds)",
                seconds=args.await_seconds,
            ).consume()
            report["await_indexes_seconds"] = round(
                time.monotonic() - await_started, 6
            )
            report["constraints"] = [
                record.data()
                for record in session.run(
                    "SHOW CONSTRAINTS YIELD name, type, labelsOrTypes, properties "
                    "RETURN name, type, labelsOrTypes, properties ORDER BY name"
                )
            ]
            report["indexes"] = [
                record.data()
                for record in session.run(
                    "SHOW INDEXES YIELD name, state, type, entityType, "
                    "labelsOrTypes, properties "
                    "RETURN name, state, type, entityType, labelsOrTypes, properties "
                    "ORDER BY name"
                )
            ]
    except Exception as exc:
        report["status"] = "failed"
        report["error"] = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        if driver is not None:
            driver.close()
        if process is not None:
            rw.stop_process(process)
        report.setdefault("status", "completed")
        report["elapsed_seconds"] = round(
            (dt.datetime.now(dt.timezone.utc).astimezone() - started_at).total_seconds(),
            6,
        )
        if args.json_output is not None:
            args.json_output.parent.mkdir(parents=True, exist_ok=True)
            args.json_output.write_text(
                json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )

    print(
        f"schema ready: constraints={len(report['constraints'])} "
        f"indexes={len(report['indexes'])} "
        f"await={report['await_indexes_seconds']:.6f}s"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
