#!/usr/bin/env python3
"""Prepare FinBench, LSQB and Hetionet baseline and shared optimized databases."""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import shutil
import subprocess
import sys
import traceback
import uuid
from pathlib import Path

from import_common import REPO, configs, database_path, dataset_key, digest, engine_env, fingerprint, load_config, now, read, save
from import_sources import build_inventory, extract_snapshot, required_files
from import_storage import assert_idle, regular_files

HERE = Path(__file__).resolve().parent


def preflight(config: dict) -> dict:
    """Run before creating stores: missing source/runtime/dependencies fail early."""
    required = [Path(e["python"]) for e in config["engines"].values()]
    for name, settings in config["engines"].items():
        if name == "neo4j":
            required += [Path(settings["home"]) / "bin/neo4j-admin", Path(settings["home"]) / "bin/neo4j", Path(settings["java_home"]) / "bin/java"]
        elif name == "neug":
            required += [Path(settings["bulk_loader"]), Path(settings["root"]) / "build/src/libneug.so"]
    required += [Path(d.get("archive", d.get("source"))) for d in config["datasets"]]
    missing = [str(p) for p in required if not p.exists()]
    if missing:
        raise FileNotFoundError("Missing required inputs/runtime files:\n" + "\n".join(missing))
    programs = ["cp"]
    if config["resources"]["systemd"]:
        programs.append("systemd-run")
    if any(d.get("archive", "").endswith(".zst") for d in config["datasets"]):
        programs.append("zstd")
    for program in programs:
        if not shutil.which(program):
            raise FileNotFoundError(f"required program is absent: {program}")
    for dataset in config["datasets"]:
        if "source" in dataset:
            source = Path(dataset["source"])
            if dataset["workload"] == "hetionet":
                from hetionet_source import source_signature
                source_signature(source)
                continue
            if dataset["workload"] == "finbench" and (source / "snapshot").is_dir():
                source = source / "snapshot"
            absent = [name for name in required_files(dataset["workload"]) if not (source / name).is_file()]
            if absent:
                raise FileNotFoundError(f"{source}: missing mapped CSVs: {absent}")
    versions = {}
    for engine, settings in config["engines"].items():
        if engine == "neug":
            code = "import json,yaml,neug_py_bind; from neug.database import Database; print(json.dumps({'binding':neug_py_bind.__file__}))"
        else:
            code = f"import json,yaml,{engine}; print(json.dumps({{'version':{engine}.__version__,'module':{engine}.__file__}}))"
        result = subprocess.run([settings["python"], "-c", code], env=engine_env(config, engine, Path("/tmp")), text=True, capture_output=True)
        if result.returncode:
            raise RuntimeError(f"{engine} runtime preflight failed:\n{result.stderr}")
        versions[engine] = json.loads(result.stdout)
        binaries = [Path(settings["python"]).resolve()]
        if engine == "neug":
            binding = Path(versions[engine]["binding"]).resolve()
            root = Path(settings["root"])
            if not any(p in binding.parents for p in (root / "build", root / "tools/python_bind")):
                raise RuntimeError(f"unexpected installed NeuG binding: {binding}")
            binaries += [binding, Path(settings["bulk_loader"]), root / "build/src/libneug.so"]
        elif engine == "kuzu":
            binaries += sorted(Path(versions[engine]["module"]).parent.glob("*.so"))
        else:
            binaries += sorted((Path(settings["home"]) / "lib").glob("neo4j-kernel-*.jar"))
            binaries += [Path(settings["java_home"]) / "bin/java"]
        versions[engine]["artifacts"] = [{"path": str(p), "sha256": digest(p)} for p in binaries]
    return versions


def source_inventory(config, dataset, run_dir):
    directory = run_dir / dataset_key(dataset)
    directory.mkdir(parents=True, exist_ok=True)
    inventory_file = directory / "source-inventory.json"
    stamp_file = directory / "source-stamp.json"
    stamp = {"dataset": dataset, "samples_per_table": config["samples_per_table"], "mapping_hashes": [digest(p) for p in configs(dataset["workload"])]}
    need_csv = any(not database_path(config, dataset, engine, "baseline").exists() for engine in config["engines"])
    if dataset["workload"] == "hetionet":
        from hetionet_source import source_signature, freeze_source, build_inventory as het_inventory
        hashes, provenance, data = source_signature(Path(dataset["source"]))
        stamp["source_sha256"] = hashes
        source = directory / "input"
        if stamp_file.exists():
            if read(stamp_file) != stamp:
                raise ValueError("Hetionet source changed; use a new run directory and review existing stores")
            if inventory_file.exists() and (not need_csv or source.is_dir()):
                return inventory_file
        if source.exists():
            source.rename(directory / f"incomplete-input-{uuid.uuid4().hex}")
        freeze_source(Path(dataset["source"]), source, hashes, data)
        print("Checking all Hetionet node IDs, edge endpoints, metadata counts and property samples", flush=True)
        inventory = het_inventory(source, config["samples_per_table"])
        inventory["edge_resolution"] = provenance
        inventory["original_source"] = dataset["source"]
        save(inventory_file, inventory)
        save(stamp_file, stamp)
        return inventory_file
    if "archive" in dataset:
        archive = Path(dataset["archive"])
        stamp["archive_sha256"] = digest(archive)
        if dataset.get("sha256") and stamp["archive_sha256"].lower() != dataset["sha256"].lower():
            raise ValueError(f"archive SHA256 mismatch: {archive}")
        source = directory / "input"
    else:
        source = Path(dataset["source"])
        if dataset["workload"] == "finbench" and (source / "snapshot").is_dir():
            source = source / "snapshot"
        stamp["csv_sha256"] = {name: digest(source / name) for name in sorted(required_files(dataset["workload"]))}
    if stamp_file.exists():
        if read(stamp_file) != stamp:
            raise ValueError(f"source/schema changed for {dataset_key(dataset)}; use a new run directory and explicitly review existing databases")
        if inventory_file.exists() and (not need_csv or source.is_dir()):
            return inventory_file
    if "archive" in dataset:
        if source.exists():
            # This run owns this extraction directory. Preserve incomplete work
            # rather than treating a partially extracted archive as valid input.
            source.rename(directory / f"incomplete-input-{len(list(directory.glob('incomplete-input-*')))}")
        print(f"Extracting {dataset_key(dataset)} snapshot", flush=True)
        extract_snapshot(Path(dataset["archive"]), source, dataset["workload"])
    print(f"Counting and sampling source CSVs: {dataset_key(dataset)}", flush=True)
    inventory = build_inventory(source, dataset["workload"], config["samples_per_table"])
    save(inventory_file, inventory)
    save(stamp_file, stamp)
    return inventory_file


def tree_stamp(path: Path):
    return {name: [p.stat().st_size, p.stat().st_mtime_ns] for name, p in regular_files(path).items() if p.name not in {"database_lock", "neugdb.lock"}}


def run_stage(config, dataset, engine, stage, target, run_dir, inventory, code_hash, runtime, source=None):
    name = f"{dataset_key(dataset)}/{engine}/{stage}-{target.name}"
    stage_root = run_dir / name
    stage_root.mkdir(parents=True, exist_ok=True)
    complete = stage_root / "complete.json"
    signature = fingerprint({"config": config, "inventory": read(inventory)["fingerprint"], "code": code_hash, "runtime": runtime})
    if stage == "validate" and complete.exists():
        previous = read(complete)
        if previous.get("signature") == signature and previous.get("tree") == tree_stamp(target):
            print(f"REUSE {name}", flush=True)
            return read(Path(previous["result"]))
    attempt = stage_root / f"attempt-{len(list(stage_root.glob('attempt-*'))) + 1:03d}"
    attempt.mkdir()
    temporary = attempt / "tmp"
    temporary.mkdir()
    job = {"config": config, "dataset": dataset, "engine": engine, "stage": stage, "target": str(target), "inventory": str(inventory), "stage_dir": str(attempt), "result": str(attempt / "result.json")}
    if source is not None:
        job["source"] = str(source)
    save(attempt / "job.json", job)
    command = [config["engines"][engine]["python"], "-u", str(HERE / "import_worker.py"), "--job", str(attempt / "job.json")]
    env = engine_env(config, engine, temporary)
    if config["resources"]["systemd"]:
        unit = "db-prepare-" + fingerprint(str(attempt))[:20]
        wrapper = ["systemd-run", "--user", "--wait", "--pipe", "--collect", "--quiet", "--unit=" + unit,
                   "-p", f"MemoryMax={config['resources']['memory_gib']}G", "-p", "MemorySwapMax=0"]
        if config["resources"].get("cpus"):
            wrapper += ["-p", "AllowedCPUs=" + config["resources"]["cpus"]]
        for key in ("TMPDIR", "PYTHONDONTWRITEBYTECODE", "PYTHONNOUSERSITE", "NEUG_ROOT", "NEUG_DISABLE_INDEX_REWRITE", "GLOG_minloglevel", "PYTHONPATH", "LD_LIBRARY_PATH"):
            if key in env:
                wrapper.append(f"--setenv={key}={env[key]}")
        command = wrapper + command
    save(attempt / "command.json", {"argv": command, "started": now(), "resource_limits_enforced": config["resources"]["systemd"]})
    save(run_dir / "status.json", {"status": "running", "stage": name, "log": str(attempt / "stage.log"), "time": now()})
    print(f"START {name}; log={attempt / 'stage.log'}", flush=True)
    with (attempt / "stage.log").open("w") as log:
        process = subprocess.run(command, stdout=log, stderr=subprocess.STDOUT, env=env)
    if process.returncode or not Path(job["result"]).exists():
        raise RuntimeError(f"{name} failed (exit {process.returncode}); inspect {attempt / 'stage.log'} and rerun the same command to resume")
    result = read(Path(job["result"]))
    if result.get("status") != "passed":
        raise RuntimeError(f"{name} did not pass")
    save(complete, {"status": "passed", "signature": signature, "result": job["result"], "tree": tree_stamp(target) if stage == "validate" else None, "finished": now()})
    shutil.rmtree(temporary)
    print(f"PASSED {name}", flush=True)
    return result


def run(config, run_dir, args, runtime):
    run_dir.mkdir(parents=True, exist_ok=True)
    with (run_dir / "controller.lock").open("a") as lock, contextlib.ExitStack() as locks:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        config_file = run_dir / "config.json"
        if config_file.exists() and read(config_file) != config:
            raise ValueError("run directory belongs to another configuration")
        save(config_file, config)
        save(run_dir / "status.json", {"status": "running", "stage": "source-preflight", "time": now()})
        if (run_dir / "acceptance.json").exists():
            history = run_dir / "history"
            history.mkdir(exist_ok=True)
            (run_dir / "acceptance.json").rename(history / f"acceptance-{uuid.uuid4().hex}.json")
        sources = sorted(HERE.glob("*.py"))
        for dataset in config["datasets"]:
            sources += list(configs(dataset["workload"]))
            sources += [REPO / f"Neo4j/scripts/import/import_{dataset['workload']}.py"]
            if dataset["workload"] == "hetionet":
                sources += [REPO / f"{engine}/scripts/import/import_hetionet.py" for engine in ("Kuzu", "NeuG")]
        sources += [REPO / "Kuzu/scripts/import/import_mapped_sf1.py", REPO / "NeuG/scripts/import/import_workload.py", REPO / "Neo4j/scripts/import/neo4j_admin.py"]
        code = {str(p.relative_to(REPO)): digest(p) for p in set(sources)}
        code_hash = fingerprint(code)
        archive = run_dir / "sources" / code_hash
        for relative in code:
            destination = archive / (relative + ".txt")
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(REPO / relative, destination)
        save(archive / "manifest.json", code)
        save(run_dir / "runtime.json", runtime)
        records = []
        for dataset in config["datasets"]:
            save(run_dir / "status.json", {"status": "running", "stage": f"{dataset_key(dataset)}/source-inventory", "time": now()})
            inventory = source_inventory(config, dataset, run_dir)
            source_info = read(inventory)
            for engine in config["engines"]:
                baseline = database_path(config, dataset, engine, "baseline")
                optimized = database_path(config, dataset, engine, "optimized")
                baseline.parent.mkdir(parents=True, exist_ok=True)
                database_lock = locks.enter_context((baseline.parent / f".{dataset['workload']}.prepare.lock").open("a"))
                fcntl.flock(database_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                owned_import = run_dir / dataset_key(dataset) / engine / f"import-{baseline.name}/complete.json"
                adopted = run_dir / dataset_key(dataset) / engine / "adoption.json"
                if baseline.exists():
                    if not (owned_import.exists() or adopted.exists() or args.adopt_existing or args.validate_only):
                        raise FileExistsError(f"existing baseline requires --adopt-existing: {baseline}")
                elif args.validate_only:
                    raise FileNotFoundError(baseline)
                else:
                    run_stage(config, dataset, engine, "import", baseline, run_dir, inventory, code_hash, runtime[engine])
                assert_idle(baseline)
                a = run_stage(config, dataset, engine, "validate", baseline, run_dir, inventory, code_hash, runtime[engine])
                if not owned_import.exists():
                    save(adopted, {"database": str(baseline), "source_fingerprint": source_info["fingerprint"], "validated_against_source": True, "original_import_provenance_certified": False})
                copy_marker = run_dir / dataset_key(dataset) / engine / f"copy-{optimized.name}/complete.json"
                if not optimized.exists():
                    if args.validate_only:
                        raise FileNotFoundError(optimized)
                    copy = run_stage(config, dataset, engine, "copy", optimized, run_dir, inventory, code_hash, runtime[engine], baseline)
                elif copy_marker.exists():
                    copy = read(Path(read(copy_marker)["result"]))
                    run_stage(config, dataset, engine, "independence", optimized, run_dir, inventory, code_hash, runtime[engine], baseline)
                elif args.adopt_existing or args.validate_only or adopted.exists():
                    copy = run_stage(config, dataset, engine, "independence", optimized, run_dir, inventory, code_hash, runtime[engine], baseline)
                else:
                    raise FileExistsError(f"existing optimized database requires --adopt-existing: {optimized}")
                b = run_stage(config, dataset, engine, "validate", optimized, run_dir, inventory, code_hash, runtime[engine])
                if a["checks"] != b["checks"]:
                    raise ValueError("baseline/optimized count checks differ")
                records.append({"dataset": dataset_key(dataset), "engine": engine, "baseline": str(baseline), "optimized": str(optimized), "nodes": a["nodes"], "edges": a["edges"], "counts_per_database": len(a["checks"]), "samples_per_database": len(a["samples"]), "initial_copy_bytes_certified": copy.get("initial_copy_bytes_certified", True), "no_hardlinks": copy["no_hardlinks"]})
        save(run_dir / "acceptance.json", {"status": "passed", "databases_ready": 2 * len(records), "records": records, "optimization_indexes_ready": False, "performance_started": False, "finished": now()})
        save(run_dir / "status.json", {"status": "completed", "databases_ready": 2 * len(records), "time": now()})
        if not args.keep_inputs:
            for dataset in config["datasets"]:
                extracted = run_dir / dataset_key(dataset) / "input"
                if ("archive" in dataset or dataset["workload"] == "hetionet") and extracted.exists():
                    shutil.rmtree(extracted)
        print(f"All {2 * len(records)} databases passed; evidence: {run_dir}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("plan", "run", "status"))
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--run-dir", type=Path, help="Stable evidence directory; rerun with the same path to resume")
    parser.add_argument("--adopt-existing", action="store_true", help="Validate existing databases against the source; never replace them")
    parser.add_argument("--validate-only", action="store_true", help="Require all stores to exist; only run source/schema/data/independence checks")
    parser.add_argument("--keep-inputs", action="store_true", help="Keep extracted CSVs after successful completion")
    args = parser.parse_args()
    config = load_config(args.config)
    run_dir = (args.run_dir or Path(config["work_root"]) / fingerprint(config)[:16]).resolve()
    root = Path(config["database_root"])
    if run_dir == root or root in run_dir.parents or run_dir in root.parents:
        parser.error("run-dir must be outside the database directory tree")
    if args.command == "status":
        print(json.dumps(read(run_dir / "status.json"), indent=2, ensure_ascii=False))
        return
    runtime = preflight(config)
    if args.command == "plan":
        print(json.dumps({"run_dir": str(run_dir), "runtime": runtime, "databases": [{"dataset": dataset_key(d), "engine": e, "baseline": str(database_path(config, d, e, "baseline")), "optimized": str(database_path(config, d, e, "optimized"))} for d in config["datasets"] for e in config["engines"]], "optimization_indexes_ready": False, "performance_started": False}, indent=2))
        return
    try:
        run(config, run_dir, args, runtime)
    except BlockingIOError:
        # A second controller must not overwrite the active controller's status.
        raise RuntimeError("another preparation process holds the run/database lock") from None
    except Exception as error:
        if (run_dir / "config.json").exists() and read(run_dir / "config.json") == config:
            save(run_dir / "status.json", {"status": "failed", "error": str(error), "traceback": traceback.format_exc(), "time": now()})
        raise


if __name__ == "__main__":
    main()
