"""Shared configuration and durable records for database preparation."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[4]
ENGINES = ("neo4j", "kuzu", "neug")
WORKLOADS = ("finbench", "lsqb", "hetionet")


def digest(path: Path) -> str:
    result = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(8 * 1024**2), b""):
            result.update(block)
    return result.hexdigest()


def fingerprint(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def save(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + f".{os.getpid()}.tmp")
    temporary.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n")
    temporary.replace(path)


def read(path: Path):
    return json.loads(path.read_text())


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def configs(workload: str) -> tuple[Path, ...]:
    if workload == "hetionet":
        return ()  # Schema is derived from the versioned source TSV metadata.
    root = REPO / "NeuG/scripts/import/configs" / workload
    return root / f"graph-{workload}.yaml", root / (
        "import-finbench-sf1.yaml" if workload == "finbench" else "import-lsqb.yaml"
    )


def load_config(path: Path) -> dict:
    config = read(path)
    root = path.resolve().parent

    def resolve(value):
        p = Path(value).expanduser()
        return str((root / p).resolve())

    for key in ("database_root", "work_root"):
        config[key] = resolve(config[key])
    a, b = (Path(config[k]) for k in ("database_root", "work_root"))
    if a == b or a in b.parents or b in a.parents:
        raise ValueError("database_root and work_root must be separate directory trees")
    resources = config.setdefault("resources", {})
    for key, default in (("memory_gib", 64), ("threads", 24), ("query_threads", 1)):
        resources.setdefault(key, default)
        if type(resources[key]) is not int or resources[key] < 1:
            raise ValueError(f"resources.{key} must be a positive integer")
    resources.setdefault("systemd", True)
    if type(resources["systemd"]) is not bool:
        raise ValueError("resources.systemd must be a boolean")
    if "cpus" in resources and not re.fullmatch(r"\d+(?:-\d+)?(?:,\d+(?:-\d+)?)*", resources["cpus"]):
        raise ValueError("resources.cpus must be a CPU list, such as 0-23")
    config.setdefault("samples_per_table", 3)
    if type(config["samples_per_table"]) is not int or config["samples_per_table"] < 1:
        raise ValueError("samples_per_table must be a positive integer")
    if not config.get("engines") or set(config["engines"]) - set(ENGINES):
        raise ValueError("engines must select neo4j, kuzu and/or neug")
    for name, engine in config["engines"].items():
        # Resolving a venv/bin/python symlink to /usr/bin/python discards the
        # virtual environment and silently selects a different package set.
        executable = Path(engine.get("python", sys.executable)).expanduser()
        engine["python"] = os.path.abspath(root / executable)
        required = {"neo4j": ("home", "java_home"), "kuzu": (), "neug": ("root",)}[name]
        for key in required:
            engine[key] = resolve(engine[key])
        if name == "neo4j":
            engine.setdefault("port", 17894)
            if type(engine["port"]) is not int or not 1024 <= engine["port"] <= 65535:
                raise ValueError("neo4j.port must be between 1024 and 65535")
            engine.setdefault("heap_gib", 4)
            engine.setdefault("pagecache_gib", 16)
            if any(type(engine[k]) is not int or engine[k] < 1 for k in ("heap_gib", "pagecache_gib")):
                raise ValueError("Neo4j heap/pagecache sizes must be positive integers")
            if engine["heap_gib"] + engine["pagecache_gib"] >= resources["memory_gib"]:
                raise ValueError("Neo4j heap + page cache must leave room inside memory_gib")
        if name == "kuzu":
            engine.setdefault("buffer_pool_gib", max(1, resources["memory_gib"] // 3))
            if type(engine["buffer_pool_gib"]) is not int or not 0 < engine["buffer_pool_gib"] < resources["memory_gib"]:
                raise ValueError("Kuzu buffer pool must be positive and below memory_gib")
        if name == "neug":
            engine["bulk_loader"] = resolve(engine.get("bulk_loader", str(Path(engine["root"]) / "build/tools/utils/bulk_loader")))
    seen = set()
    if not config.get("datasets"):
        raise ValueError("datasets must not be empty")
    for dataset in config["datasets"]:
        if dataset["workload"] == "hetionet":
            dataset.setdefault("version", "1.0")
            if dataset["version"] != "1.0" or "scale" in dataset or "archive" in dataset or "source" not in dataset:
                raise ValueError("Hetionet uses version '1.0' and a source directory, not an SF scale/archive")
        elif dataset["workload"] not in WORKLOADS or type(dataset.get("scale")) is not int or dataset["scale"] not in (1, 10):
            raise ValueError("Supported inputs: FinBench/LSQB SF1/SF10 and Hetionet v1.0")
        key = dataset_key(dataset)
        if key in seen:
            raise ValueError(f"duplicate dataset: {key}")
        seen.add(key)
        if ("archive" in dataset) == ("source" in dataset):
            raise ValueError(f"{key}: specify exactly one of archive or source")
        field = "archive" if "archive" in dataset else "source"
        dataset[field] = resolve(dataset[field])
        source = Path(dataset[field])
        if a == source or a in source.parents or source in a.parents or b == source or b in source.parents or source in b.parents:
            raise ValueError("Source data must be outside database_root and work_root")
        if "sha256" in dataset and not re.fullmatch("[a-fA-F0-9]{64}", dataset["sha256"]):
            raise ValueError(f"{key}: invalid archive sha256")
    return config


def dataset_key(dataset: dict) -> str:
    if dataset["workload"] == "hetionet":
        return "hetionet-v1.0"
    return f"{dataset['workload']}-sf{dataset['scale']}"


def database_path(config: dict, dataset: dict, engine: str, variant: str) -> Path:
    directory = "hetionet" if dataset["workload"] == "hetionet" else f"sf{dataset['scale']}"
    return Path(config["database_root"]) / directory / engine / f"{dataset['workload']}-{variant}"


def engine_env(config: dict, engine: str, temporary: Path) -> dict:
    env = os.environ.copy()
    env.update(TMPDIR=str(temporary), PYTHONDONTWRITEBYTECODE="1")
    if engine == "neug":
        root = Path(config["engines"][engine]["root"])
        env.update(NEUG_ROOT=str(root), NEUG_DISABLE_INDEX_REWRITE="1", GLOG_minloglevel="2")
        env["PYTHONPATH"] = os.pathsep.join(str(p) for p in (root / "tools/python_bind", root / "build/tools/python_bind"))
        env["LD_LIBRARY_PATH"] = os.pathsep.join(str(root / p) for p in (
            "build/src", "build/lib", "build/third_party/mimalloc", "build/third_party/arrow/lib", "build/third_party/protobuf/lib"
        ))
    return env
