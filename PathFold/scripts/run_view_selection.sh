#!/usr/bin/env bash
# The Python body keeps argument vectors intact and needs only the standard
# library until the existing selection CLI starts a production stage.
set -euo pipefail
export PYTHONDONTWRITEBYTECODE=1
exec "${VIEW_SELECTION_PYTHON:-python3}" - "$0" "$@" <<'PY'
import argparse
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import time


SCRIPT = Path(sys.argv[1]).resolve()
REPOSITORY = SCRIPT.parent.parent
sys.path.insert(0, str(REPOSITORY))
from selection.run_storage import configure_environment, validate_destination
import selection.run_storage as run_storage
METHODS = {"greedy": "plan-approx", "exact": "plan-exact",
           "frequency": "frequency-first", "density": "single-gain-density",
           "coverage": "frequency-coverage"}


def positive_int(value):
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("must be positive")
    return number


def positive_seconds(value):
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError("must be finite and positive")
    return number


def interpreter(value):
    # Preserve a virtualenv's invocation path rather than resolving its symlink.
    if "/" in value:
        return str(Path(value).expanduser().absolute())
    return shutil.which(value) or value


def sha256(path):
    result = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(block)
    return result.hexdigest()


def save(path, value):
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
    temporary.replace(path)


def read(path):
    return json.loads(path.read_text())


def now():
    return datetime.now(timezone.utc).isoformat()


def check_selection(root, budgets, methods):
    rows = read(root / "selections/selection-summary.json")
    expected = {(budget, METHODS[method]) for budget in budgets for method in methods}
    identities = [(row["budget_bytes"], row["method"]) for row in rows]
    if len(identities) != len(set(identities)) or set(identities) != expected:
        raise ValueError("Selection summary does not cover every requested budget/method")
    for row in rows:
        if row.get("selection_status") != "completed":
            raise ValueError("Selection is incomplete: " + str(row["budget_bytes"]) + "/" + row["method"])
        folder = root / "selections" / str(row["budget_bytes"]) / row["method"]
        decision = read(folder / "selection.json")
        deployment = read(folder / "deployment-selection.json")
        if decision.get("selection_status") != "completed" or deployment.get("feasible") is not True:
            raise ValueError("Selection lacks a completed feasible deployment: " + str(folder))
        if row["method"] == "plan-exact" and not (
                decision.get("optimal") is True
                and decision.get("optimal_for_supplied_plans") is True
                and decision.get("statistics", {}).get("status") == "OPTIMAL"
                and decision.get("certificate", {}).get("strict_improvement_status") == "INFEASIBLE"):
            raise ValueError("Exact selection lacks both optimum certificates: " + str(folder))
    return len(rows)


def main():
    parser = argparse.ArgumentParser(
        prog=str(SCRIPT.relative_to(REPOSITORY)),
        description="Generate complete plans, price them from metadata, and select views. "
                    "Starts from an existing candidate enumeration; never opens a database or executes FILL.",
        epilog="Use a fresh output path. No overwrite or automatic retry is supported. "
               "See selection/docs/execution-flow.md for input contracts and complete SET requests.")
    for name, help_text in (
            ("enumeration", "Candidate enumeration JSON, including queries and execution counts"),
            ("source-schema", "Source graph schema YAML used to generate complete plans"),
            ("hypothetical-schema", "Schema YAML including the generated native index fields/types"),
            ("statistics", "Frozen statistics JSON for metadata-only pricing"),
            ("storage", "Native candidate ID -> storage record {value: bytes}, or {storage: ...}"),
            ("engine", "Path to the estimate_index_queries executable, not a database directory"),
            ("output", "New output directory; even an existing empty directory is refused")):
        parser.add_argument("--" + name, type=Path, required=True, help=help_text)
    parser.add_argument("--budgets", required=True, help="Comma-separated nonnegative integer bytes, e.g. 0,1000000000,16000000000")
    parser.add_argument("--methods", default="greedy,exact,frequency,density", help="Comma-separated greedy,exact,frequency,coverage,density")
    parser.add_argument("--baseline-plans", type=Path, help="Manifest of original-query wire-column metadata and its input/output hashes")
    parser.add_argument("--resource-schema", type=Path, help="Physical source schema with verified native label-frontier capacity")
    parser.add_argument("--python", default=sys.executable, help="Python interpreter for generate and price")
    parser.add_argument("--solver-python", help="Python interpreter for select; defaults to --python")
    parser.add_argument("--workers", type=positive_int, default=4, help="Metadata pricing workers (default: 4)")
    parser.add_argument("--batch-size", type=positive_int, default=64)
    parser.add_argument("--timeout", type=positive_seconds, default=600, help="Seconds per metadata batch")
    parser.add_argument("--solver-workers", type=positive_int, default=1)
    parser.add_argument("--exact-timeout", type=positive_seconds, default=3600, help="Exact solver time limit in seconds")
    parser.add_argument("--max-evaluations", type=positive_int, default=100000)
    parser.add_argument("--max-views", type=positive_int, help="Maximum views in one complete generated plan; default is generator policy")
    parser.add_argument("--max-plans", type=positive_int, default=65536)
    parser.add_argument("--max-combinations", type=positive_int, default=131072)
    parser.add_argument("--dry-run", action="store_true", help="Validate paths and print commands/hashes; create no files and start no stages")
    args = parser.parse_args(sys.argv[2:])
    try:
        budgets = sorted(set(int(value) for value in args.budgets.split(",")))
        if not budgets or min(budgets) < 0:
            raise ValueError
    except ValueError:
        parser.error("--budgets must be comma-separated nonnegative integer bytes")
    methods = args.methods.split(",")
    if not methods or len(set(methods)) != len(methods) or set(methods) - METHODS.keys():
        parser.error("--methods must list distinct greedy, exact, frequency, coverage or density")

    # Resolve relative inputs from the caller's working directory. Stages run
    # from the repository so `python -m selection` also works from elsewhere.
    root = args.output.expanduser().absolute()
    if root.exists() or root.is_symlink():
        parser.error("Output already exists; use a fresh directory to preserve prior evidence: " + str(root))
    root = root.resolve()
    try:
        root = validate_destination(root)
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        parser.error(str(error))
    paths = {name: getattr(args, name).expanduser().resolve() for name in
             ("enumeration", "source_schema", "hypothetical_schema", "statistics", "storage", "engine")}
    for name in ("baseline_plans", "resource_schema"):
        if getattr(args, name) is not None:
            paths[name] = getattr(args, name).expanduser().resolve()
    for name, path in paths.items():
        if not path.is_file():
            parser.error("Missing input file --" + name.replace("_", "-") + ": " + str(path))
    if not os.access(paths["engine"], os.X_OK):
        parser.error("--engine must be executable")
    python = interpreter(args.python)
    solver = interpreter(args.solver_python) if args.solver_python else python
    for executable in {python, solver}:
        if not os.access(executable, os.X_OK) or not Path(executable).is_file():
            parser.error("Python interpreter is not executable: " + executable)

    generate = [python, "-m", "selection", "generate-plans", "--enumeration", str(paths["enumeration"]),
                "--schema", str(paths["source_schema"]), "--output", str(root / "plans"),
                "--max-plans", str(args.max_plans), "--max-combinations", str(args.max_combinations)]
    if args.max_views is not None:
        generate += ["--max-views", str(args.max_views)]
    if "baseline_plans" in paths:
        generate += ["--baseline-plans", str(paths["baseline_plans"])]
    price = [python, "-m", "selection", "price", "--enumeration", str(root / "plans/native-enumeration.json"),
             "--prepared", str(root / "plans/prepared.json"), "--builds", str(root / "plans/native-builds.json"),
             "--schema", str(paths["hypothetical_schema"]), "--statistics", str(paths["statistics"]),
             "--storage", str(paths["storage"]), "--engine", str(paths["engine"]),
             "--output", str(root / "priced"), "--workers", str(args.workers),
             "--batch-size", str(args.batch_size), "--timeout", str(args.timeout)]
    if "resource_schema" in paths:
        price += ["--resource-schema", str(paths["resource_schema"])]
    select = [solver, "-m", "selection", "select", "--problem", str(root / "priced/problem.json"),
              "--enumeration", str(root / "plans/native-enumeration.json"), "--universe-mapping", "exact",
              "--budgets", ",".join(map(str, budgets)), "--methods", args.methods,
              "--output", str(root / "selections"), "--workers", str(args.solver_workers),
              "--time-limit", str(args.exact_timeout), "--max-evaluations", str(args.max_evaluations)]
    steps = [("generate", generate), ("price", price), ("select", select)]
    inputs = {str(path): sha256(path) for path in {*paths.values(), SCRIPT, Path(run_storage.__file__).resolve()}}
    plan = dict(version="view-selection-three-stage-launcher-v1", repository=str(REPOSITORY),
                output=str(root), input_sha256=inputs, budgets_bytes=budgets, methods=methods,
                stages=[dict(name=name, argv=command, display=shlex.join(command)) for name, command in steps],
                starts_from="existing_candidate_enumeration", database_query_executions=0,
                physical_fills=0, runtime_benchmark_included=False)
    if args.dry_run:
        print(json.dumps(plan, ensure_ascii=False, indent=2))
        return 0

    # Exclusive creation closes the race with another launcher. Never reuse a
    # partial result, even if a previous run failed before its first stage.
    root.mkdir(parents=True, exist_ok=False)
    configure_environment(root)
    save(root / "launch-plan.json", plan)
    attempt = dict(status="running", started_utc=now(), owner_pid=os.getpid(), stages=[])
    save(root / "launch-attempt.json", attempt)
    stage = None
    try:
        for name, command in steps:
            validate_destination(root)
            for path, expected in inputs.items():
                if sha256(path) != expected:
                    raise ValueError("Input changed after launch preparation: " + path)
            stage = dict(name=name, status="running", started_utc=now(), log=str(root / (name + ".log")))
            attempt["stages"].append(stage)
            save(root / "launch-attempt.json", attempt)
            print("RUN " + name + ": " + shlex.join(command), flush=True)
            started = time.monotonic()
            with (root / (name + ".log")).open("x") as log:
                process = subprocess.run(command, cwd=REPOSITORY, stdout=log, stderr=subprocess.STDOUT)
            stage.update(returncode=process.returncode, elapsed_seconds=time.monotonic() - started)
            if process.returncode:
                raise RuntimeError(name + " exited " + str(process.returncode) + "; inspect " + stage["log"])
            if name == "price" and read(root / "priced/completed.json").get("status") != "passed":
                raise ValueError("Pricing did not publish a complete problem")
            if name == "select":
                attempt["completed_selections"] = check_selection(root, budgets, methods)
            stage.update(status="passed", finished_utc=now())
            save(root / "launch-attempt.json", attempt)
        for path, expected in inputs.items():
            if sha256(path) != expected:
                raise ValueError("Input changed during selection: " + path)
        outputs = ("plans/generation-summary.json", "priced/manifest.json", "priced/problem.json",
                   "priced/completed.json", "selections/selection-summary.json")
        attempt.update(status="passed", finished_utc=now(),
                       output_sha256={name: sha256(root / name) for name in outputs})
        save(root / "launch-attempt.json", attempt)
        print("Completed generation, metadata pricing and selection: " + str(root), flush=True)
        return 0
    except (Exception, KeyboardInterrupt) as error:
        if stage and stage["status"] == "running":
            stage.update(status="failed", finished_utc=now())
        attempt.update(status="failed", finished_utc=now(), error=str(error) or type(error).__name__)
        save(root / "launch-attempt.json", attempt)
        print("Failed; all stage evidence is preserved in " + str(root) + ": " + attempt["error"], file=sys.stderr)
        return 130 if isinstance(error, KeyboardInterrupt) else 1


raise SystemExit(main())
PY
