#!/usr/bin/env python3
"""Import NeuG workload datasets with local import configs and NeuG bulk_loader."""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import os
import shutil
import subprocess
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import yaml

DATA_ROOT = os.environ.get("PATHFOLD_DATA_ROOT", "data")  # see experiments/environment.md


LOCAL_NEUG_ROOT = Path(
    os.environ.get("NEUG_ROOT", str(Path.home() / "workspace" / "neug"))
).expanduser().resolve()
DEFAULT_BULK_LOADER = LOCAL_NEUG_ROOT / "build" / "tools" / "utils" / "bulk_loader"
CONFIG_ROOT = Path(__file__).resolve().parent / "configs"
TMP_CONFIG_DIR = Path("/tmp/neug-local-import-configs")


@dataclass(frozen=True)
class WorkloadImport:
    name: str
    graph_config: Path
    import_config: Path
    data_dir: Path
    db_dir: Path


WORKLOADS = {
    "ic-sf1": WorkloadImport(
        name="ic-sf1",
        graph_config=CONFIG_ROOT / "ldbc" / "graph.yaml",
        import_config=CONFIG_ROOT / "ldbc" / "import.yaml",
        data_dir=Path(DATA_ROOT, "datasets/ldbc-ic/social_network-sf1-CsvComposite-LongDateFormatter"),
        db_dir=Path(DATA_ROOT, "imported_data/pathfold/ic-sf1"),
    ),
    "ic-sf10": WorkloadImport(
        name="ic-sf10",
        graph_config=CONFIG_ROOT / "ldbc" / "graph.yaml",
        import_config=CONFIG_ROOT / "ldbc" / "import.yaml",
        data_dir=Path(
            DATA_ROOT, "datasets/ldbc-ic/"
            "social_network-sf10-CsvComposite-StringDateFormatter"
        ),
        db_dir=Path(DATA_ROOT, "imported_data/pathfold/ic-sf10"),
    ),
    "bi-sf1": WorkloadImport(
        name="bi-sf1",
        graph_config=CONFIG_ROOT / "ldbc" / "graph-bi.yaml",
        import_config=CONFIG_ROOT / "ldbc" / "import-bi-sf1.yaml",
        data_dir=Path(
            DATA_ROOT, "datasets/ldbc-bi/bi-sf1-composite-projected-fk/graphs/csv/bi/"
            "composite-projected-fk/initial_snapshot"
        ),
        db_dir=Path(DATA_ROOT, "imported_data/pathfold/bi-sf1"),
    ),
    "bi-sf10": WorkloadImport(
        name="bi-sf10",
        graph_config=CONFIG_ROOT / "ldbc" / "graph-bi.yaml",
        import_config=CONFIG_ROOT / "ldbc" / "import-bi-sf1.yaml",
        data_dir=Path(
            DATA_ROOT, "datasets/ldbc-bi/"
            "bi-sf10-composite-projected-fk/graphs/csv/bi/"
            "composite-projected-fk/initial_snapshot"
        ),
        db_dir=Path(DATA_ROOT, "imported_data/pathfold/bi-sf10"),
    ),
    "finbench-sf1": WorkloadImport(
        name="finbench-sf1",
        graph_config=CONFIG_ROOT / "finbench" / "graph-finbench.yaml",
        import_config=CONFIG_ROOT / "finbench" / "import-finbench-sf1.yaml",
        data_dir=Path(DATA_ROOT, "datasets/finbench/sf1/snapshot"),
        db_dir=Path(DATA_ROOT, "imported_data/pathfold/finbench-sf1"),
    ),
    "finbench-sf10": WorkloadImport(
        name="finbench-sf10",
        graph_config=CONFIG_ROOT / "finbench" / "graph-finbench.yaml",
        import_config=CONFIG_ROOT / "finbench" / "import-finbench-sf1.yaml",
        data_dir=Path(DATA_ROOT, "datasets/finbench/sf10/snapshot"),
        db_dir=Path(DATA_ROOT, "imported_data/pathfold/finbench-sf10"),
    ),
    "lsqb-sf1": WorkloadImport(
        name="lsqb-sf1",
        graph_config=CONFIG_ROOT / "lsqb" / "graph-lsqb.yaml",
        import_config=CONFIG_ROOT / "lsqb" / "import-lsqb.yaml",
        data_dir=Path(DATA_ROOT, "datasets/lsqb/social-network-sf1-projected-fk"),
        db_dir=Path(DATA_ROOT, "imported_data/pathfold/lsqb-sf1"),
    ),
    "lsqb-sf10": WorkloadImport(
        name="lsqb-sf10",
        graph_config=CONFIG_ROOT / "lsqb" / "graph-lsqb.yaml",
        import_config=CONFIG_ROOT / "lsqb" / "import-lsqb.yaml",
        data_dir=Path(DATA_ROOT, "datasets/lsqb/social-network-sf10-projected-fk"),
        db_dir=Path(DATA_ROOT, "imported_data/pathfold/lsqb-sf10"),
    ),
}


def load_yaml(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as handle:
        return yaml.safe_load(handle)


def write_yaml(path: Path, doc: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        yaml.safe_dump(doc, handle, sort_keys=False)


def prepare_import_config(workload: WorkloadImport, config_dir: Path | None = None) -> Path:
    doc = load_yaml(workload.import_config)
    doc.setdefault("loading_config", {}).setdefault("data_source", {})["location"] = str(workload.data_dir)
    if workload.name.startswith("bi-"):
        for section in ("vertex_mappings", "edge_mappings"):
            for mapping in doc.get(section, []) or []:
                inputs = mapping.get("inputs", []) or []
                if not inputs:
                    continue
                relative_dir = Path(inputs[0]).parent
                csv_files = sorted((workload.data_dir / relative_dir).glob("*.csv"))
                if not csv_files:
                    raise FileNotFoundError(
                        f"{workload.name} has no CSV files in {workload.data_dir / relative_dir}"
                    )
                mapping["inputs"] = [str(path.relative_to(workload.data_dir)) for path in csv_files]
    out = (config_dir or TMP_CONFIG_DIR) / f"import-{workload.name}.yaml"
    write_yaml(out, doc)
    return out


@contextmanager
def prepared_input(workload: WorkloadImport):
    """Convert IC birthday millis while linking all other source files."""
    if not workload.name.startswith("ic-") or "LongDateFormatter" not in workload.data_dir.name:
        yield workload
        return

    with tempfile.TemporaryDirectory(prefix="neug-ic-input-") as temporary:
        prepared = Path(temporary)
        (prepared / "static").symlink_to(workload.data_dir / "static", target_is_directory=True)
        dynamic = prepared / "dynamic"
        dynamic.mkdir()
        for source in (workload.data_dir / "dynamic").iterdir():
            if source.name != "person_0_0.csv":
                (dynamic / source.name).symlink_to(source)

        source_person = workload.data_dir / "dynamic" / "person_0_0.csv"
        target_person = dynamic / "person_0_0.csv"
        with source_person.open("r", encoding="utf-8", newline="") as source_handle, target_person.open(
            "w", encoding="utf-8", newline=""
        ) as target_handle:
            reader = csv.reader(source_handle, delimiter="|")
            writer = csv.writer(target_handle, delimiter="|", lineterminator="\n")
            header = next(reader)
            birthday_index = header.index("birthday")
            writer.writerow(header)
            for row in reader:
                millis = int(row[birthday_index])
                row[birthday_index] = dt.datetime.fromtimestamp(
                    millis / 1000, tz=dt.timezone.utc
                ).date().isoformat()
                writer.writerow(row)

        yield replace(workload, data_dir=prepared)


def mapping_inputs(import_doc: dict[str, Any], data_dir: Path) -> list[Path]:
    paths: list[Path] = []
    for section in ("vertex_mappings", "edge_mappings"):
        for mapping in import_doc.get(section, []) or []:
            for item in mapping.get("inputs", []) or []:
                paths.append(data_dir / item)
    return paths


def preflight(workload: WorkloadImport, import_config: Path, bulk_loader: Path) -> None:
    required = [bulk_loader, workload.graph_config, workload.import_config, workload.data_dir]
    missing_required = [path for path in required if not path.exists()]
    if missing_required:
        raise FileNotFoundError("missing required paths:\n" + "\n".join(str(path) for path in missing_required))
    import_doc = load_yaml(import_config)
    missing_inputs = [path for path in mapping_inputs(import_doc, workload.data_dir) if not path.exists()]
    if missing_inputs:
        preview = "\n".join(str(path) for path in missing_inputs[:20])
        raise FileNotFoundError(f"{workload.name} has {len(missing_inputs)} missing input files:\n{preview}")


def ensure_target(db_dir: Path, overwrite: bool) -> None:
    if db_dir.exists() and any(db_dir.iterdir()):
        if not overwrite:
            raise FileExistsError(f"{db_dir} exists and is not empty; pass --overwrite to replace it")
        shutil.rmtree(db_dir)
    db_dir.mkdir(parents=True, exist_ok=True)


def import_one(
    workload: WorkloadImport,
    overwrite: bool,
    parallelism: int,
    build_csr_in_mem: bool,
    use_mmap_vector: bool,
    bulk_loader: Path,
    config_dir: Path | None = None,
) -> None:
    import_config = prepare_import_config(workload, config_dir)
    preflight(workload, import_config, bulk_loader)
    ensure_target(workload.db_dir, overwrite)

    cmd = [
        str(bulk_loader),
        "-g",
        str(workload.graph_config),
        "-l",
        str(import_config),
        "-d",
        str(workload.db_dir),
        "-p",
        str(parallelism),
    ]
    if build_csr_in_mem:
        cmd.append("--build-csr-in-mem")
    if use_mmap_vector:
        cmd.append("--use-mmap-vector")

    print(" ".join(cmd), flush=True)
    subprocess.run(cmd, check=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workload", choices=sorted(WORKLOADS), action="append")
    parser.add_argument("--all", action="store_true", help="import all supported workloads")
    parser.add_argument("--overwrite", action="store_true", help="replace an existing non-empty target database directory")
    parser.add_argument("--bulk-loader", type=Path, default=DEFAULT_BULK_LOADER, help="path to NeuG bulk_loader binary")
    parser.add_argument("--config-dir", type=Path, help="directory for this run's resolved import YAML files")
    parser.add_argument("--data-dir", type=Path, help="override the input directory; requires one --workload")
    parser.add_argument("--db-dir", type=Path, help="override the target database directory; requires one --workload")
    parser.add_argument("-p", "--parallelism", type=int, default=4)
    parser.add_argument("--build-csr-in-mem", action="store_true", default=True)
    parser.add_argument("--no-build-csr-in-mem", dest="build_csr_in_mem", action="store_false")
    parser.add_argument("--use-mmap-vector", action="store_true")
    args = parser.parse_args()

    if args.all:
        names = list(WORKLOADS)
    elif args.workload:
        names = args.workload
    else:
        parser.error("pass --all or at least one --workload")
    if (args.data_dir or args.db_dir) and len(names) != 1:
        parser.error("--data-dir and --db-dir require exactly one --workload")

    for name in names:
        workload = WORKLOADS[name]
        if args.data_dir:
            workload = replace(workload, data_dir=args.data_dir.expanduser().resolve())
        if args.db_dir:
            workload = replace(workload, db_dir=args.db_dir.expanduser().resolve())
        with prepared_input(workload) as active_workload:
            print(f"=== importing {name} into {active_workload.db_dir} with {args.bulk_loader} ===", flush=True)
            import_one(
                active_workload,
                overwrite=args.overwrite,
                parallelism=args.parallelism,
                build_csr_in_mem=args.build_csr_in_mem,
                use_mmap_vector=args.use_mmap_vector,
                bulk_loader=args.bulk_loader,
                config_dir=args.config_dir,
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
