#!/usr/bin/env python3
"""Build the canonical BI SF30 index set in schema-first order.

The plan takes one parameter sample for every parameterized index. It executes
all deduplicated ALTER/CREATE/DROP statements first, then one FILL statement at
a time. A checkpoint is written after every N completed FILL statements.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import sys
import time
from typing import Any

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "NeuG/scripts/benchmark"))
sys.path.insert(0, str(ROOT / "experiments/_shared/scripts/benchmark"))

import run_workload as rw
import neug_experiment as neug_exp


APPROVED_FILL_TARGETS = {
    "PERSON": {"countryname", "likecount", "bi8messagecount", "bi13messagecount",
               "bi16messagecounta", "bi16messagecountb"},
    "COMMENT": {"likecount", "replycount"},
    "POST": {"likecount", "replycount", "creatorid", "creatorfirstname", "creatorlastname"},
    "KNOWS": {
        "bi14_case1_fwd", "bi14_case1_rev", "bi14_case2_fwd", "bi14_case2_rev",
        "bi14_case3_fwd", "bi14_case3_rev", "bi14_case4_fwd", "bi14_case4_rev",
        "biweightedreplyforward", "biweightedpostreplyforward",
        "biweightedreplyreverse", "biweightedpostreplyreverse",
        "bi20studypaircount", "bi20minyeargap", "windowinteractionsum",
    },
    "TAG": {"bi2window1messagecount", "bi2window2messagecount"},
}
APPROVED_RELATIONS = {
    "ROOT_POST",
    "ROOT_FORUM",
    "BI_PERSON_COUNTRY",
    "BI11_SAME_COUNTRY_KNOWS",
    "BI4_FORUM_COUNTRY_MEMBERS",
    "BI4_MESSAGE_COUNT",
}
PARAMETER_QUERIES = (2, 8, 13, 15, 16)
VARIANT_QUERY = {2: "bi-2a", 8: "bi-8a", 13: "bi-13", 15: "bi-15a", 16: "bi-16a"}
SCHEMA_PREFIXES = ("ALTER ", "CREATE ", "DROP ")
FILL_HEADER = re.compile(
    r"^\s*FILL\s+([A-Za-z_]\w*)\s*\(\s*([A-Za-z_]\w*(?:\s*,\s*[A-Za-z_]\w*)*)?\s*\)",
    re.IGNORECASE | re.DOTALL,
)
CREATE_RELATION = re.compile(
    r"^\s*CREATE\s+REL\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([A-Za-z_]\w*)",
    re.IGNORECASE,
)
ALTER_PROPERTY = re.compile(
    r"^\s*ALTER\s+TABLE\s+([A-Za-z_]\w*)\s+ADD\s+(?:IF\s+NOT\s+EXISTS\s+)?"
    r"([A-Za-z_]\w*)\s+(.+)$",
    re.IGNORECASE | re.DOTALL,
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True,
                        help="clean BI SF30 NeuG database copy")
    parser.add_argument("--output", type=Path, required=True,
                        help="new directory for the plan and execution records")
    parser.add_argument(
        "--stage", choices=("plan", "schema", "fill", "all", "finish"), default="all"
    )
    parser.add_argument("--sample-index", type=int, default=1,
                        help="one parameter group used for parameter-dependent indexes")
    parser.add_argument("--threads", type=int, default=64, help="FILL thread count")
    parser.add_argument("--checkpoint-every", type=int, default=5,
                        help="checkpoint after this many completed FILL statements")
    parser.add_argument("--final-checkpoint-only", action="store_true",
                        help="resume remaining FILLs and checkpoint only after the last one")
    parser.add_argument("--resume", action="store_true",
                        help="skip schema or FILL units already recorded as successful")
    parser.add_argument("--skip-fill-maintainers", action="store_true",
                        help="do not register incremental FILL maintenance")
    parser.add_argument("--allow-active-database", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.sample_index < 1:
        parser.error("--sample-index must be positive")
    if args.threads < 1:
        parser.error("--threads must be positive")
    if args.checkpoint_every < 1:
        parser.error("--checkpoint-every must be positive")
    return args


def load_module(name: str, path: Path) -> object:
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load module: {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def statement_body(statement: str) -> str:
    text = re.sub(r"(?s)/\*.*?\*/", "", statement)
    text = re.sub(r"(?m)//.*$", "", text).strip()
    return text


def body_keyword(statement: str) -> str:
    text = statement_body(statement)
    return text.split(None, 1)[0].upper() if text else ""


def normalize(statement: str) -> str:
    return " ".join(statement.split())


def sql_statement(statement: str) -> str:
    return statement.strip().rstrip(";").strip() + ";"


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def registry_and_plan() -> tuple[dict[int, dict[str, Any]], dict[int, list[Path]], dict[int, Path]]:
    entries: dict[int, dict[str, Any]] = {}
    payload = read_json(ROOT / "NeuG/queries/automatic-selected.json")
    for item in payload["queries"]:
        if item["workload"] != "bi":
            continue
        number = int(item["query"][2:])
        entries[number] = {
            "static": [ROOT / "NeuG/queries" / value for value in item["index"]],
            "parameter": [ROOT / "NeuG/queries" / value for value in item["parameter_index"]],
        }
    static: dict[int, list[Path]] = {}
    parameter: dict[int, Path] = {}
    seen: set[Path] = set()
    for number in sorted(entries):
        for path in entries[number]["static"]:
            if path not in seen:
                seen.add(path)
                static.setdefault(number, []).append(path)
        if entries[number]["parameter"]:
            if len(entries[number]["parameter"]) != 1:
                raise ValueError(f"BI{number} must have exactly one parameter index")
            parameter[number] = entries[number]["parameter"][0]
    if tuple(parameter) != PARAMETER_QUERIES:
        raise ValueError(f"unexpected BI parameter index owners: {tuple(parameter)}")
    for path in [path for paths in static.values() for path in paths] + list(parameter.values()):
        if not path.is_file():
            raise ValueError(f"missing index definition: {path}")
    return entries, static, parameter


def parameter_bindings(sample_index: int) -> dict[int, dict[str, Any]]:
    path = ROOT / "parameters/bi-sf30/experiment-benchmark.csv"
    wanted = {VARIANT_QUERY[number]: number for number in PARAMETER_QUERIES}
    result: dict[int, dict[str, Any]] = {}
    with path.open(newline="", encoding="utf-8") as handle:
        for row in csv.DictReader(handle, delimiter="|"):
            if int(row["sample_index"]) != sample_index or row["query"] not in wanted:
                continue
            bindings: dict[str, Any] = {}
            for typed_name, value in json.loads(row["parameters"]).items():
                name, kind = typed_name.split(":", 1)
                if kind in {"INT", "LONG", "ID"}:
                    value = int(value)
                elif kind == "STRING[]":
                    value = value.split(";") if value else []
                elif kind in {"DATE", "DATETIME"}:
                    value = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
                    if value.tzinfo is not None:
                        value = value.astimezone(dt.timezone.utc).replace(tzinfo=None)
                bindings[name] = value
            result[wanted[row["query"]]] = bindings
    if set(result) != set(PARAMETER_QUERIES):
        missing = sorted(set(PARAMETER_QUERIES) - set(result))
        raise ValueError(f"sample {sample_index} is missing parameter indexes for BI{missing}")
    return result


def render_parameter_setup(number: int, params: dict[str, Any], path: Path,
                           renderer: object, split_statements: object) -> list[str]:
    if number in (2, 8, 16):
        display = {
            key: value.date().isoformat() if isinstance(value, dt.datetime) else value
            for key, value in params.items()
        }
        return list(split_statements(renderer.render(f"bi{number}", display)["setup"]))
    text = path.read_text(encoding="utf-8")
    if number == 13:
        if text.count("{}") != 1:
            raise ValueError("BI13 parameter definition must have one placeholder")
        end_date = params["endDate"]
        text = text.replace("{}", end_date.date().isoformat(), 1)
    elif number == 15:
        text = text.replace("$startDate", renderer.sql_literal(params["startDate"]))
        text = text.replace("$endDate", renderer.sql_literal(params["endDate"]))
    else:
        raise ValueError(f"unsupported parameter owner: BI{number}")
    return list(split_statements(text))


def schema_identity(statement: str) -> tuple[str, str] | None:
    statement = statement_body(statement)
    relation = CREATE_RELATION.match(statement)
    if relation:
        return "relation", relation.group(1).upper()
    alter = ALTER_PROPERTY.match(statement)
    if alter:
        return "property", f"{alter.group(1).upper()}.{alter.group(2).lower()}"
    return None


def fill_identity(statement: str) -> tuple[str, tuple[str, ...]]:
    statement = statement_body(statement)
    match = FILL_HEADER.match(statement)
    if not match:
        raise ValueError(f"cannot identify FILL target: {normalize(statement)[:160]}")
    table = match.group(1).upper()
    columns = tuple(value.strip() for value in (match.group(2) or "").split(",") if value.strip())
    return table, tuple(value.lower() for value in columns)


def validate_fill_target(table: str, columns: tuple[str, ...]) -> None:
    column_set = {column.lower() for column in columns}
    if table in APPROVED_RELATIONS:
        if columns:
            raise ValueError(f"relation FILL {table} unexpectedly has columns: {columns}")
        return
    expected = APPROVED_FILL_TARGETS.get(table)
    if expected is None or not column_set <= expected:
        raise ValueError(f"unexpected FILL target: {table}({', '.join(columns)})")


def build_plan(sample_index: int) -> dict[str, Any]:
    entries, static, parameter = registry_and_plan()
    bindings = parameter_bindings(sample_index)
    renderer = load_module(
        "sf30_bi_node_renderer",
        ROOT / "NeuG/scripts/benchmark/render_bi_node_indexes.py",
    )
    workloads: list[dict[str, Any]] = []
    for number, paths in sorted(static.items()):
        for path in paths:
            workloads.append({
                "query": f"BI{number}",
                "kind": "static",
                "path": str(path.relative_to(ROOT)),
                "statements": neug_exp.statements(path.read_text(encoding="utf-8")),
            })
    for number, path in sorted(parameter.items()):
        workloads.append({
            "query": f"BI{number}",
            "kind": "parameter",
            "path": str(path.relative_to(ROOT)),
            "parameters": bindings[number],
            "statements": render_parameter_setup(
                number, bindings[number], path, renderer, neug_exp.statements
            ),
        })

    schema: list[dict[str, Any]] = []
    schema_seen: set[str] = set()
    schema_identities: dict[tuple[str, str], str] = {}
    fills: list[dict[str, Any]] = []
    fill_seen: dict[tuple[str, tuple[str, ...]], str] = {}
    pending_resets: list[dict[str, str]] = []
    for workload in workloads:
        for statement in workload["statements"]:
            statement = statement_body(statement)
            if not statement:
                continue
            keyword = body_keyword(statement)
            if keyword in {"ALTER", "CREATE", "DROP"}:
                key = normalize(statement)
                if key in schema_seen:
                    continue
                schema_seen.add(key)
                identity = schema_identity(statement)
                if identity:
                    previous = schema_identities.get(identity)
                    if previous is not None and previous != key:
                        raise ValueError(f"conflicting schema definitions for {identity[1]}")
                    schema_identities[identity] = key
                schema.append({
                    "source": workload["path"],
                    "kind": keyword,
                    "identity": list(identity) if identity else None,
                    "statement": statement,
                })
            elif keyword == "FILL":
                table, columns = fill_identity(statement)
                validate_fill_target(table, columns)
                target_key = (table, columns)
                normalized = normalize(statement)
                previous = fill_seen.get(target_key)
                if previous is not None:
                    if previous != normalized:
                        raise ValueError(
                            f"conflicting FILL definitions for {table}({', '.join(columns)})"
                        )
                    pending_resets = []
                    continue
                fill_seen[target_key] = normalized
                fills.append({
                    "index": len(fills) + 1,
                    "query": workload["query"],
                    "phase": workload["kind"],
                    "source": workload["path"],
                    "target": {"table": table, "columns": list(columns)},
                    "resets": pending_resets,
                    "statement": statement,
                })
                pending_resets = []
            elif keyword == "MATCH":
                pending_resets.append({"source": workload["path"], "statement": statement})
            elif keyword in {"CALL", "CHECKPOINT", ""}:
                continue
            else:
                raise ValueError(f"unsupported index statement in {workload['path']}: {keyword}")
        if pending_resets:
            raise ValueError(f"reset statements without a following FILL in {workload['path']}")

    if not schema or not fills:
        raise ValueError("the generated plan is empty")
    return {
        "format_version": 1,
        "dataset": "bi-sf30",
        "scale": "sf30",
        "sample_index": sample_index,
        "source_registry": "NeuG/queries/automatic-selected.json",
        "parameter_source": "parameters/bi-sf30/experiment-benchmark.csv",
        "static_index_files": [
            str(path.relative_to(ROOT)) for paths in static.values() for path in paths
        ],
        "parameter_index_files": {
            f"BI{number}": str(path.relative_to(ROOT)) for number, path in parameter.items()
        },
        "schema": schema,
        "fills": fills,
        "counts": {
            "static_files": len(workloads) - len(parameter),
            "parameter_files": len(parameter),
            "schema": len(schema),
            "fill": len(fills),
        },
    }


def checkpoint_indices(fill_count: int, every: int) -> list[int]:
    return sorted(set(range(every, fill_count + 1, every)) | {fill_count})


def render_files(plan: dict[str, Any], output: Path, checkpoint_every: int) -> None:
    schema_lines = [
        f"/* access_mode: schema */\n// schema {index}: {item['source']}\n"
        f"{sql_statement(item['statement'])}"
        for index, item in enumerate(plan["schema"], 1)
    ]
    (output / "schema.cypher").write_text("\n\n".join(schema_lines) + "\n", encoding="utf-8")

    checkpoints = set(checkpoint_indices(len(plan["fills"]), checkpoint_every))
    fill_lines = []
    for item in plan["fills"]:
        for reset in item["resets"]:
            fill_lines.append(
                f"/* access_mode: update */\n"
                f"// reset before index {item['index']}: {reset['source']}\n"
                f"{sql_statement(reset['statement'])}"
            )
        fill_lines.append(
            f"/* access_mode: update */\n"
            f"// index {item['index']} {item['query']} {item['phase']} {item['source']}\n"
            f"{sql_statement(item['statement'])}"
        )
        if item["index"] in checkpoints:
            fill_lines.append(
                f"/* access_mode: update */\n"
                f"// checkpoint after {item['index']} FILL statements\nCHECKPOINT;"
            )
    (output / "fill.cypher").write_text("\n\n".join(fill_lines) + "\n", encoding="utf-8")
    (output / "all.cypher").write_text(
        "\n\n".join(schema_lines + fill_lines) + "\n", encoding="utf-8"
    )
    write_json(output / "plan.json", {
        **plan,
        "checkpoint_every": checkpoint_every,
        "checkpoint_after_fills": sorted(checkpoints),
    })


def recorded_events(output: Path) -> list[dict[str, Any]]:
    path = output / "events.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def append_event(output: Path, event: dict[str, Any]) -> None:
    with (output / "events.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(event, ensure_ascii=False) + "\n")
        handle.flush()


def show_indexes(connection: object) -> list[Any]:
    result = rw.execute_neug(connection, "CALL SHOW_INDEXES() RETURN *", {}, "read")
    return [rw.json_safe(row) for row in rw.materialize_rows(result, 0)]


def execute(connection: object, statement: str, mode: str) -> list[Any]:
    result = rw.execute_neug(connection, statement, {}, mode)
    return [rw.json_safe(row) for row in rw.materialize_rows(result, 0)]


def prepare_environment(args: argparse.Namespace) -> None:
    os.environ["NEUG_DISABLE_INDEX_REWRITE"] = "1"
    os.environ["NEUG_KEEP_EMPTY_FILL_INDEX"] = "1"
    if args.skip_fill_maintainers:
        os.environ["NEUG_BENCHMARK_SKIP_FILL_MAINTAINERS"] = "1"
    else:
        os.environ.pop("NEUG_BENCHMARK_SKIP_FILL_MAINTAINERS", None)


def validate_database(args: argparse.Namespace, output: Path) -> None:
    database = args.database.resolve()
    if not (database / "graph.yaml").is_file():
        raise ValueError(f"not a NeuG database: {database}")
    if not args.allow_active_database and (database / "neugdb.lock").exists():
        raise ValueError(f"database is active: {database / 'neugdb.lock'}")
    if output.exists() and not args.resume:
        raise ValueError(f"output already exists; use --resume or a new --output: {output}")
    if args.stage in {"schema", "all"} and (output / "schema-complete.json").exists() and not args.resume:
        raise ValueError("schema stage is already recorded; use --resume")
    if args.stage in {"fill", "all"} and not args.resume and (output / "events.jsonl").exists():
        raise ValueError("FILL execution is already recorded; use --resume")


def run_schema(neug: object, args: argparse.Namespace, output: Path, plan: dict[str, Any]) -> None:
    marker = output / "schema-complete.json"
    if args.resume and marker.exists():
        print("schema: already complete", flush=True)
        return
    started = time.perf_counter()
    db, connection = rw.open_neug_database(neug, str(args.database), False, args.threads,
                                           checkpoint_on_close=False)
    try:
        catalog = show_indexes(connection)
        if catalog:
            raise ValueError(f"schema stage requires a clean database; catalog={catalog}")
        records = []
        for index, item in enumerate(plan["schema"], 1):
            before = time.perf_counter()
            execute(connection, item["statement"], "schema")
            seconds = time.perf_counter() - before
            record = {
                "event": "schema-complete",
                "index": index,
                "source": item["source"],
                "kind": item["kind"],
                "seconds": seconds,
                "statement_sha256": sha256(item["statement"]),
            }
            append_event(output, record)
            records.append(record)
            print(f"schema {index}/{len(plan['schema'])} {item['kind']} {seconds:.3f}s", flush=True)
        before = time.perf_counter()
        execute(connection, "CHECKPOINT", "update")
        checkpoint_seconds = time.perf_counter() - before
        after_clean = not show_indexes(connection)
        if not after_clean:
            raise ValueError("schema-only checkpoint unexpectedly contains FILL indexes")
    finally:
        rw.close_if_possible(connection)
        rw.close_if_possible(db)
    write_json(marker, {
        "status": "PASS",
        "database": str(args.database.resolve()),
        "threads": args.threads,
        "statements": len(plan["schema"]),
        "seconds": time.perf_counter() - started,
        "checkpoint_seconds": checkpoint_seconds,
        "catalog_empty_after_schema": after_clean,
        "records": records,
    })
    print(f"schema PASS ({len(plan['schema'])} statements, checkpoint {checkpoint_seconds:.3f}s)",
          flush=True)


def execute_fill_units(connection: object, args: argparse.Namespace, output: Path,
                       plan: dict[str, Any], completed: set[int],
                       started: float) -> tuple[list[Any], set[int]]:
    checkpoints = (
        {len(plan["fills"])}
        if args.final_checkpoint_only
        else set(checkpoint_indices(len(plan["fills"]), args.checkpoint_every))
    )
    for item in plan["fills"]:
        index = item["index"]
        if index in completed:
            print(f"fill {index}/{len(plan['fills'])} already complete", flush=True)
            continue
        for reset in item["resets"]:
            execute(connection, reset["statement"], "update")
        print(f"fill {index}/{len(plan['fills'])} starting {item['query']} {item['source']}",
              flush=True)
        before = time.perf_counter()
        rows = execute(connection, item["statement"], "update")
        seconds = time.perf_counter() - before
        record = {
            "event": "fill-complete",
            "status": "PASS",
            "index": index,
            "query": item["query"],
            "phase": item["phase"],
            "source": item["source"],
            "target": item["target"],
            "seconds": seconds,
            "row_count": len(rows),
            "statement_sha256": sha256(item["statement"]),
            "threads": args.threads,
        }
        append_event(output, record)
        completed.add(index)
        print(
            f"fill {index}/{len(plan['fills'])} {item['query']} {item['phase']} "
            f"{item['target']['table']}({','.join(item['target']['columns'])}) "
            f"{seconds:.3f}s rows={len(rows)} elapsed={time.perf_counter()-started:.3f}s",
            flush=True,
        )
        if index in checkpoints:
            print(f"checkpoint after fill {index} starting", flush=True)
            before = time.perf_counter()
            execute(connection, "CHECKPOINT", "update")
            checkpoint_seconds = time.perf_counter() - before
            append_event(output, {
                "event": "checkpoint-complete",
                "status": "PASS",
                "after_fill": index,
                "seconds": checkpoint_seconds,
            })
            print(f"checkpoint after fill {index}: {checkpoint_seconds:.3f}s", flush=True)
    catalog = show_indexes(connection)
    write_json(output / "catalog.json", catalog)
    return catalog, checkpoints


def write_acceptance(args: argparse.Namespace, output: Path, plan: dict[str, Any],
                     completed: set[int], checkpoints: set[int], started: float) -> None:
    events = recorded_events(output)
    expected = set(range(1, len(plan["fills"]) + 1))
    if completed != expected:
        raise ValueError(f"incomplete FILL set: missing {sorted(expected - completed)}")
    write_json(output / "acceptance.json", {
        "status": "PASS",
        "database": str(args.database.resolve()),
        "threads": args.threads,
        "sample_index": plan["sample_index"],
        "checkpoint_every": args.checkpoint_every,
        "checkpoint_after_fills": sorted(checkpoints),
        "schema_statements": len(plan["schema"]),
        "fill_statements": len(plan["fills"]),
        "elapsed_seconds": time.perf_counter() - started,
        "fill_maintainers": "skipped" if args.skip_fill_maintainers else "registered",
        "catalog_entries": len(show_indexes_cache(events, output)),
    })
    print("FILL PASS", flush=True)


def run_fills(neug: object, args: argparse.Namespace, output: Path, plan: dict[str, Any]) -> None:
    marker = output / "schema-complete.json"
    if not marker.exists():
        raise ValueError(f"run the schema stage first: {marker}")
    events = recorded_events(output)
    completed = {
        int(event["index"]) for event in events
        if event.get("event") == "fill-complete" and event.get("status") == "PASS"
    }
    if completed and not args.resume:
        raise ValueError("completed FILL units exist; use --resume")
    db, connection = rw.open_neug_database(neug, str(args.database), False, args.threads,
                                           checkpoint_on_close=False)
    started = time.perf_counter()
    try:
        _, checkpoints = execute_fill_units(connection, args, output, plan, completed, started)
    finally:
        rw.close_if_possible(connection)
        rw.close_if_possible(db)
    write_acceptance(args, output, plan, completed, checkpoints, started)


def run_direct(neug: object, args: argparse.Namespace, output: Path, plan: dict[str, Any]) -> None:
    """Execute schema and FILL on one connection, with no schema-only checkpoint."""
    started = time.perf_counter()
    db, connection = rw.open_neug_database(neug, str(args.database), False, args.threads,
                                           checkpoint_on_close=False)
    completed: set[int] = set()
    try:
        catalog = show_indexes(connection)
        if catalog:
            raise ValueError(f"direct build requires a clean database; catalog={catalog}")
        for index, item in enumerate(plan["schema"], 1):
            before = time.perf_counter()
            execute(connection, item["statement"], "schema")
            seconds = time.perf_counter() - before
            append_event(output, {
                "event": "schema-complete",
                "index": index,
                "source": item["source"],
                "kind": item["kind"],
                "seconds": seconds,
                "statement_sha256": sha256(item["statement"]),
                "checkpointed": False,
            })
            print(
                f"schema {index}/{len(plan['schema'])} {item['kind']} {seconds:.3f}s "
                f"elapsed={time.perf_counter()-started:.3f}s",
                flush=True,
            )
        print("schema complete; starting FILL without schema-only checkpoint", flush=True)
        _, checkpoints = execute_fill_units(connection, args, output, plan, completed, started)
    finally:
        rw.close_if_possible(connection)
        rw.close_if_possible(db)
    write_acceptance(args, output, plan, completed, checkpoints, started)


def run_finish(neug: object, args: argparse.Namespace, output: Path, plan: dict[str, Any]) -> None:
    """Resume fills already persisted by the latest checkpoint, then checkpoint once."""
    events = recorded_events(output)
    checkpoints = [
        int(event["after_fill"]) for event in events
        if event.get("event") == "checkpoint-complete" and event.get("status") == "PASS"
    ]
    if not checkpoints:
        raise ValueError("finish stage requires a completed checkpoint")
    persisted_through = max(checkpoints)
    completed = {
        int(event["index"]) for event in events
        if event.get("event") == "fill-complete"
        and event.get("status") == "PASS"
        and int(event["index"]) <= persisted_through
    }
    if not completed:
        raise ValueError("finish stage requires recorded completed FILLs")
    started = time.perf_counter()
    db, connection = rw.open_neug_database(neug, str(args.database), False, args.threads,
                                           checkpoint_on_close=False)
    try:
        if not show_indexes(connection):
            raise ValueError("finish stage requires a checkpoint containing earlier FILL indexes")
        _, checkpoints = execute_fill_units(connection, args, output, plan, completed, started)
    finally:
        rw.close_if_possible(connection)
        rw.close_if_possible(db)
    write_acceptance(args, output, plan, completed, checkpoints, started)


def show_indexes_cache(events: list[dict[str, Any]], output: Path) -> list[Any]:
    path = output / "catalog.json"
    return read_json(path) if path.exists() else []


def main() -> int:
    args = parse_args()
    output = args.output.resolve()
    validate_database(args, output)
    plan = build_plan(args.sample_index)
    output.mkdir(parents=True, exist_ok=True)
    render_files(plan, output, args.checkpoint_every)
    write_json(output / "run.json", {
        "database": str(args.database.resolve()),
        "sample_index": args.sample_index,
        "threads": args.threads,
        "checkpoint_every": args.checkpoint_every,
        "final_checkpoint_only": args.final_checkpoint_only,
        "stage": args.stage,
        "skip_fill_maintainers": args.skip_fill_maintainers,
        "plan_sha256": sha256((output / "plan.json").read_text(encoding="utf-8")),
        "command": sys.argv,
    })
    planned_checkpoints = (
        [len(plan["fills"])]
        if args.final_checkpoint_only
        else checkpoint_indices(len(plan["fills"]), args.checkpoint_every)
    )
    print(
        f"PLAN schema={plan['counts']['schema']} fill={plan['counts']['fill']} "
        f"sample={args.sample_index} threads={args.threads} checkpoints={planned_checkpoints}",
        flush=True,
    )
    if args.stage == "plan":
        return 0

    prepare_environment(args)
    neug = rw.import_local_neug(None)
    if args.stage == "all":
        run_direct(neug, args, output, plan)
    elif args.stage == "finish":
        run_finish(neug, args, output, plan)
    else:
        if args.stage == "schema":
            run_schema(neug, args, output, plan)
        if args.stage == "fill":
            run_fills(neug, args, output, plan)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
