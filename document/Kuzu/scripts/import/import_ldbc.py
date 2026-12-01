#!/usr/bin/env python3
"""Rebuild Kuzu LDBC SNB IC or BI SF1 from an extracted source or archive."""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import gzip
import json
import os
import shutil
import subprocess
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, TextIO

DATA_ROOT = os.environ.get("PATHFOLD_DATA_ROOT", "data")  # see experiments/environment.md


DEFAULT_ARCHIVES = {
    "ic": Path(DATA_ROOT, "datasets/ldbc_snb_ic/social_network-sf1-CsvComposite-StringDateFormatter.tar.zst"),
    "bi": Path(DATA_ROOT, "datasets/ldbc_snb_bi/bi-sf1-composite-projected-fk.tar.zst"),
}
DEFAULT_SOURCE_DIRS = {
    "ic": Path(DATA_ROOT, "datasets/ldbc-ic/social_network-sf1-CsvComposite-LongDateFormatter"),
    "bi": Path(DATA_ROOT, "datasets/ldbc-bi/bi-sf1-composite-projected-fk"),
}
DEFAULT_TARGETS = {
    "ic": Path(DATA_ROOT, "imported_data/kuzu/ic-sf1"),
    "bi": Path(DATA_ROOT, "imported_data/kuzu/bi-sf1"),
}
DEFAULT_LOG_ROOT = Path(DATA_ROOT, "logs/kuzu/import")

NODE_COLUMNS = {
    "PLACE": [("id", "INT64"), ("name", "STRING"), ("url", "STRING"), ("type", "STRING")],
    "PERSON": [
        ("id", "INT64"),
        ("firstName", "STRING"),
        ("lastName", "STRING"),
        ("gender", "STRING"),
        ("birthday", "DATE"),
        ("creationDate", "TIMESTAMP"),
        ("locationIP", "STRING"),
        ("browserUsed", "STRING"),
        ("language", "STRING"),
        ("email", "STRING"),
    ],
    "COMMENT": [
        ("id", "INT64"),
        ("creationDate", "TIMESTAMP"),
        ("locationIP", "STRING"),
        ("browserUsed", "STRING"),
        ("content", "STRING"),
        ("length", "INT32"),
    ],
    "POST": [
        ("id", "INT64"),
        ("imageFile", "STRING"),
        ("creationDate", "TIMESTAMP"),
        ("locationIP", "STRING"),
        ("browserUsed", "STRING"),
        ("language", "STRING"),
        ("content", "STRING"),
        ("length", "INT32"),
    ],
    "FORUM": [("id", "INT64"), ("title", "STRING"), ("creationDate", "TIMESTAMP")],
    "ORGANISATION": [("id", "INT64"), ("type", "STRING"), ("name", "STRING"), ("url", "STRING")],
    "TAGCLASS": [("id", "INT64"), ("name", "STRING"), ("url", "STRING")],
    "TAG": [("id", "INT64"), ("name", "STRING"), ("url", "STRING")],
}

NODE_SOURCES = {
    "ic": {
        "PLACE": "static/place_0_0.csv",
        "PERSON": "dynamic/person_0_0.csv",
        "COMMENT": "dynamic/comment_0_0.csv",
        "POST": "dynamic/post_0_0.csv",
        "FORUM": "dynamic/forum_0_0.csv",
        "ORGANISATION": "static/organisation_0_0.csv",
        "TAGCLASS": "static/tagclass_0_0.csv",
        "TAG": "static/tag_0_0.csv",
    },
    "bi": {
        "PLACE": "static/Place",
        "PERSON": "dynamic/Person",
        "COMMENT": "dynamic/Comment",
        "POST": "dynamic/Post",
        "FORUM": "dynamic/Forum",
        "ORGANISATION": "static/Organisation",
        "TAGCLASS": "static/TagClass",
        "TAG": "static/Tag",
    },
}


@dataclass(frozen=True)
class RelSource:
    table: str
    source: str
    from_table: str
    to_table: str
    properties: tuple[tuple[str, str], ...] = ()


IC_REL_SOURCES = (
    RelSource("HASCREATOR", "dynamic/comment_hasCreator_person_0_0.csv", "COMMENT", "PERSON", (("creationDate", "TIMESTAMP"),)),
    RelSource("HASCREATOR", "dynamic/post_hasCreator_person_0_0.csv", "POST", "PERSON", (("creationDate", "TIMESTAMP"),)),
    RelSource("HASTAG", "dynamic/comment_hasTag_tag_0_0.csv", "COMMENT", "TAG"),
    RelSource("HASTAG", "dynamic/post_hasTag_tag_0_0.csv", "POST", "TAG"),
    RelSource("HASTAG", "dynamic/forum_hasTag_tag_0_0.csv", "FORUM", "TAG"),
    RelSource("REPLYOF", "dynamic/comment_replyOf_comment_0_0.csv", "COMMENT", "COMMENT"),
    RelSource("REPLYOF", "dynamic/comment_replyOf_post_0_0.csv", "COMMENT", "POST"),
    RelSource("CONTAINEROF", "dynamic/forum_containerOf_post_0_0.csv", "FORUM", "POST"),
    RelSource("HASMEMBER", "dynamic/forum_hasMember_person_0_0.csv", "FORUM", "PERSON", (("joinDate", "TIMESTAMP"),)),
    RelSource("HASMODERATOR", "dynamic/forum_hasModerator_person_0_0.csv", "FORUM", "PERSON"),
    RelSource("HASINTEREST", "dynamic/person_hasInterest_tag_0_0.csv", "PERSON", "TAG"),
    RelSource("ISLOCATEDIN", "dynamic/comment_isLocatedIn_place_0_0.csv", "COMMENT", "PLACE"),
    RelSource("ISLOCATEDIN", "dynamic/person_isLocatedIn_place_0_0.csv", "PERSON", "PLACE"),
    RelSource("ISLOCATEDIN", "dynamic/post_isLocatedIn_place_0_0.csv", "POST", "PLACE"),
    RelSource("ISLOCATEDIN", "static/organisation_isLocatedIn_place_0_0.csv", "ORGANISATION", "PLACE"),
    RelSource("KNOWS", "dynamic/person_knows_person_0_0.csv", "PERSON", "PERSON", (("creationDate", "TIMESTAMP"),)),
    RelSource("LIKES", "dynamic/person_likes_comment_0_0.csv", "PERSON", "COMMENT", (("creationDate", "TIMESTAMP"),)),
    RelSource("LIKES", "dynamic/person_likes_post_0_0.csv", "PERSON", "POST", (("creationDate", "TIMESTAMP"),)),
    RelSource("WORKAT", "dynamic/person_workAt_organisation_0_0.csv", "PERSON", "ORGANISATION", (("workFrom", "INT32"),)),
    RelSource("ISPARTOF", "static/place_isPartOf_place_0_0.csv", "PLACE", "PLACE"),
    RelSource("HASTYPE", "static/tag_hasType_tagclass_0_0.csv", "TAG", "TAGCLASS"),
    RelSource("ISSUBCLASSOF", "static/tagclass_isSubclassOf_tagclass_0_0.csv", "TAGCLASS", "TAGCLASS"),
    RelSource("STUDYAT", "dynamic/person_studyAt_organisation_0_0.csv", "PERSON", "ORGANISATION", (("classYear", "INT32"),)),
)

BI_REL_SOURCES = (
    RelSource("HASCREATOR", "dynamic/Comment_hasCreator_Person", "COMMENT", "PERSON", (("creationDate", "TIMESTAMP"),)),
    RelSource("HASCREATOR", "dynamic/Post_hasCreator_Person", "POST", "PERSON", (("creationDate", "TIMESTAMP"),)),
    RelSource("HASTAG", "dynamic/Comment_hasTag_Tag", "COMMENT", "TAG", (("creationDate", "TIMESTAMP"),)),
    RelSource("HASTAG", "dynamic/Post_hasTag_Tag", "POST", "TAG", (("creationDate", "TIMESTAMP"),)),
    RelSource("HASTAG", "dynamic/Forum_hasTag_Tag", "FORUM", "TAG", (("creationDate", "TIMESTAMP"),)),
    RelSource("REPLYOF", "dynamic/Comment_replyOf_Comment", "COMMENT", "COMMENT", (("creationDate", "TIMESTAMP"),)),
    RelSource("REPLYOF", "dynamic/Comment_replyOf_Post", "COMMENT", "POST", (("creationDate", "TIMESTAMP"),)),
    RelSource("CONTAINEROF", "dynamic/Forum_containerOf_Post", "FORUM", "POST", (("creationDate", "TIMESTAMP"),)),
    RelSource("HASMEMBER", "dynamic/Forum_hasMember_Person", "FORUM", "PERSON", (("creationDate", "TIMESTAMP"),)),
    RelSource("HASMODERATOR", "dynamic/Forum_hasModerator_Person", "FORUM", "PERSON", (("creationDate", "TIMESTAMP"),)),
    RelSource("HASINTEREST", "dynamic/Person_hasInterest_Tag", "PERSON", "TAG", (("creationDate", "TIMESTAMP"),)),
    RelSource("ISLOCATEDIN", "dynamic/Comment_isLocatedIn_Country", "COMMENT", "PLACE", (("creationDate", "TIMESTAMP"),)),
    RelSource("ISLOCATEDIN", "dynamic/Person_isLocatedIn_City", "PERSON", "PLACE", (("creationDate", "TIMESTAMP"),)),
    RelSource("ISLOCATEDIN", "dynamic/Post_isLocatedIn_Country", "POST", "PLACE", (("creationDate", "TIMESTAMP"),)),
    RelSource("KNOWS", "dynamic/Person_knows_Person", "PERSON", "PERSON", (("creationDate", "TIMESTAMP"),)),
    RelSource("LIKES", "dynamic/Person_likes_Comment", "PERSON", "COMMENT", (("creationDate", "TIMESTAMP"),)),
    RelSource("LIKES", "dynamic/Person_likes_Post", "PERSON", "POST", (("creationDate", "TIMESTAMP"),)),
    RelSource("WORKAT", "dynamic/Person_workAt_Company", "PERSON", "ORGANISATION", (("workFrom", "INT32"), ("creationDate", "TIMESTAMP"))),
    RelSource("ISPARTOF", "static/Place_isPartOf_Place", "PLACE", "PLACE"),
    RelSource("HASTYPE", "static/Tag_hasType_TagClass", "TAG", "TAGCLASS"),
    RelSource("ISSUBCLASSOF", "static/TagClass_isSubclassOf_TagClass", "TAGCLASS", "TAGCLASS"),
    RelSource("STUDYAT", "dynamic/Person_studyAt_University", "PERSON", "ORGANISATION", (("classYear", "INT32"), ("creationDate", "TIMESTAMP"))),
    RelSource("ORGANISATION_ISLOCATEDIN", "static/Organisation_isLocatedIn_Place", "ORGANISATION", "PLACE"),
)

EXPECTED_COUNTS = {
    "ic": {
        "PLACE": 1460,
        "PERSON": 9892,
        "COMMENT": 2052169,
        "POST": 1003605,
        "FORUM": 90492,
        "ORGANISATION": 7955,
        "TAGCLASS": 71,
        "TAG": 16080,
        "HASCREATOR": 3055774,
        "HASTAG": 3721417,
        "REPLYOF": 2052169,
        "CONTAINEROF": 1003605,
        "HASMEMBER": 1611869,
        "HASMODERATOR": 90492,
        "HASINTEREST": 229166,
        "ISLOCATEDIN": 3073621,
        "KNOWS": 180623,
        "LIKES": 2190095,
        "WORKAT": 21654,
        "ISPARTOF": 1454,
        "HASTYPE": 16080,
        "ISSUBCLASSOF": 70,
        "STUDYAT": 7949,
    },
    "bi": {
        "PLACE": 1460,
        "PERSON": 10295,
        "COMMENT": 1739438,
        "POST": 1121226,
        "FORUM": 100827,
        "ORGANISATION": 7955,
        "TAGCLASS": 71,
        "TAG": 16080,
        "HASCREATOR": 2860664,
        "HASTAG": 3256648,
        "REPLYOF": 1739438,
        "CONTAINEROF": 1121226,
        "HASMEMBER": 2909768,
        "HASMODERATOR": 100827,
        "HASINTEREST": 238052,
        "ISLOCATEDIN": 2870959,
        "ORGANISATION_ISLOCATEDIN": 7955,
        "KNOWS": 173014,
        "LIKES": 1870268,
        "WORKAT": 22044,
        "ISPARTOF": 1454,
        "HASTYPE": 16080,
        "ISSUBCLASSOF": 70,
        "STUDYAT": 8309,
    },
}


def open_text(path: Path) -> TextIO:
    if path.suffix == ".gz":
        return gzip.open(path, "rt", encoding="utf-8", newline="")
    return path.open("r", encoding="utf-8", newline="")


def data_files(path: Path) -> list[Path]:
    if path.is_file():
        return [path]
    files = sorted(
        item
        for item in path.iterdir()
        if item.is_file() and (item.name.endswith(".csv") or item.name.endswith(".csv.gz"))
    )
    if not files:
        raise FileNotFoundError(f"no CSV data files under {path}")
    return files


def header_map(header: list[str]) -> dict[str, int]:
    return {name.casefold(): index for index, name in enumerate(header)}


def normalize_typed_value(value: str, kind: str) -> str:
    if not value or not value.lstrip("-").isdigit():
        return value
    milliseconds = int(value)
    if kind == "DATE":
        return dt.datetime.fromtimestamp(
            milliseconds / 1000, tz=dt.timezone.utc
        ).date().isoformat()
    if kind == "TIMESTAMP":
        timestamp = dt.datetime.fromtimestamp(
            milliseconds / 1000, tz=dt.timezone.utc
        ).replace(tzinfo=None)
        return timestamp.isoformat(sep=" ", timespec="milliseconds")
    return value


def normalize_node(
    files: list[Path],
    output: Path,
    columns: list[tuple[str, str]],
    row_hook: Callable[[list[str]], None] | None = None,
) -> int:
    count = 0
    with output.open("w", encoding="utf-8", newline="") as target:
        writer = csv.writer(target, delimiter="|", lineterminator="\n")
        writer.writerow([name for name, _kind in columns])
        for path in files:
            with open_text(path) as source:
                reader = csv.reader(source, delimiter="|")
                header = next(reader)
                positions = header_map(header)
                try:
                    indexes = [positions[name.casefold()] for name, _kind in columns]
                except KeyError as exc:
                    raise ValueError(f"{path} is missing node column {exc.args[0]}") from exc
                for row in reader:
                    selected = [
                        normalize_typed_value(row[index], kind)
                        for index, (_name, kind) in zip(indexes, columns, strict=True)
                    ]
                    writer.writerow(selected)
                    if row_hook is not None:
                        row_hook(selected)
                    count += 1
    return count


def normalize_rel(
    files: list[Path],
    output: Path,
    spec: RelSource,
    derived_creation_dates: dict[int, str] | None,
) -> int:
    count = 0
    with output.open("w", encoding="utf-8", newline="") as target:
        writer = csv.writer(target, delimiter="|", lineterminator="\n")
        writer.writerow(["from", "to", *[name for name, _kind in spec.properties]])
        for path in files:
            with open_text(path) as source:
                reader = csv.reader(source, delimiter="|")
                header = next(reader)
                positions = header_map(header)
                property_indexes = []
                for name, _kind in spec.properties:
                    property_indexes.append(positions.get(name.casefold()))
                present_property_indexes = {index for index in property_indexes if index is not None}
                endpoint_indexes = [
                    index for index in range(len(header)) if index not in present_property_indexes
                ]
                if len(endpoint_indexes) != 2:
                    raise ValueError(
                        f"{path} must have exactly two endpoint columns after removing "
                        f"{[name for name, _kind in spec.properties]}; header={header}"
                    )
                for row in reader:
                    values = [row[endpoint_indexes[0]], row[endpoint_indexes[1]]]
                    for (name, kind), index in zip(spec.properties, property_indexes):
                        if index is not None:
                            values.append(normalize_typed_value(row[index], kind))
                        elif name == "creationDate" and derived_creation_dates is not None:
                            try:
                                values.append(derived_creation_dates[int(row[0])])
                            except KeyError as exc:
                                raise ValueError(f"missing message creationDate for id {row[0]} in {path}") from exc
                        else:
                            raise ValueError(f"{path} is missing relationship property {name}")
                    writer.writerow(values)
                    count += 1
    return count


def extract_archive(archive: Path, work_dir: Path, dataset: str) -> Path:
    subprocess.run(["tar", "--zstd", "-xf", str(archive), "-C", str(work_dir)], check=True)
    if dataset == "ic":
        matches = list(work_dir.glob("**/dynamic/person_0_0.csv"))
        if len(matches) != 1:
            raise ValueError(f"cannot uniquely locate IC data root under {work_dir}: {len(matches)} matches")
        return matches[0].parent.parent
    matches = [path for path in work_dir.glob("**/initial_snapshot") if path.is_dir()]
    if len(matches) != 1:
        raise ValueError(f"cannot uniquely locate BI initial_snapshot under {work_dir}: {len(matches)} matches")
    return matches[0]


def locate_source_dir(source_dir: Path, dataset: str) -> Path:
    if dataset == "ic" and (source_dir / "dynamic/person_0_0.csv").is_file():
        return source_dir
    if dataset == "bi" and source_dir.name == "initial_snapshot":
        return source_dir
    pattern = "**/dynamic/person_0_0.csv" if dataset == "ic" else "**/initial_snapshot"
    matches = list(source_dir.glob(pattern))
    if dataset == "ic":
        matches = [path.parent.parent for path in matches if path.is_file()]
    else:
        matches = [path for path in matches if path.is_dir()]
    unique = list(dict.fromkeys(matches))
    if len(unique) != 1:
        raise ValueError(
            f"cannot uniquely locate {dataset.upper()} source under {source_dir}: "
            f"{len(unique)} matches"
        )
    return unique[0]


def create_schema(conn: object, dataset: str) -> None:
    for table, columns in NODE_COLUMNS.items():
        properties = ", ".join(f"{name} {kind}" for name, kind in columns)
        conn.execute(f"CREATE NODE TABLE {table} ({properties}, PRIMARY KEY(id))")
    rel_specs = IC_REL_SOURCES if dataset == "ic" else BI_REL_SOURCES
    grouped: dict[str, list[RelSource]] = {}
    for spec in rel_specs:
        grouped.setdefault(spec.table, []).append(spec)
    for table, specs in grouped.items():
        pairs = []
        seen_pairs = set()
        for spec in specs:
            pair = (spec.from_table, spec.to_table)
            if pair not in seen_pairs:
                pairs.append(f"FROM {spec.from_table} TO {spec.to_table}")
                seen_pairs.add(pair)
        properties = specs[0].properties
        property_ddl = "".join(f", {name} {kind}" for name, kind in properties)
        conn.execute(f"CREATE REL TABLE {table} ({', '.join(pairs)}{property_ddl})")


def scalar_count(conn: object, query: str) -> int:
    result = conn.execute(query)
    if not result.has_next():
        raise RuntimeError(f"count query returned no rows: {query}")
    return int(result.get_next()[0])


def aggregate_normalized_counts(normalized_counts: dict[str, object]) -> dict[str, int]:
    """Collapse per-endpoint normalization counts into Kuzu table counts."""
    counts: dict[str, int] = {}
    for key, value in normalized_counts.items():
        table = key.split(":", 1)[0]
        counts[table] = counts.get(table, 0) + int(value)
    return counts


def validate_counts(
    conn: object,
    dataset: str,
    expected_counts: dict[str, int] | None = None,
) -> dict[str, int]:
    counts: dict[str, int] = {}
    expected_counts = expected_counts or EXPECTED_COUNTS[dataset]
    for table, expected in expected_counts.items():
        if table in NODE_COLUMNS:
            actual = scalar_count(conn, f"MATCH (n:{table}) RETURN count(n)")
            kind = "vertex"
        else:
            actual = scalar_count(conn, f"MATCH ()-[r:{table}]->() RETURN count(r)")
            kind = "edge"
        print(f"{kind} {table}: expected={expected} actual={actual}", flush=True)
        if actual != expected:
            raise RuntimeError(f"{table} count mismatch: expected {expected}, got {actual}")
        counts[table] = actual
    return counts


def preflight_source(root: Path, dataset: str) -> None:
    for _table, relative in NODE_SOURCES[dataset].items():
        data_files(root / relative)
    for spec in IC_REL_SOURCES if dataset == "ic" else BI_REL_SOURCES:
        data_files(root / spec.source)


def write_report(path: Path, report: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(
        json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


def publish(build_target: Path, target: Path, overwrite: bool) -> None:
    if not target.exists():
        os.replace(build_target, target)
        return
    if not overwrite:
        raise FileExistsError(f"target exists; pass --overwrite: {target}")
    backup = target.parent / f".{target.name}-backup-{uuid.uuid4().hex}"
    os.replace(target, backup)
    try:
        os.replace(build_target, target)
    except Exception:
        os.replace(backup, target)
        raise
    shutil.rmtree(backup)


def import_dataset(
    dataset: str,
    archive: Path | None,
    source_dir: Path | None,
    target: Path,
    overwrite: bool,
    report_path: Path,
    threads: int,
    buffer_pool_size: int = 0,
) -> None:
    if source_dir is None and (archive is None or not archive.is_file()):
        raise FileNotFoundError(f"archive does not exist: {archive}")
    if source_dir is not None and not source_dir.is_dir():
        raise FileNotFoundError(f"source directory does not exist: {source_dir}")
    if target.exists() and not overwrite:
        raise FileExistsError(f"target exists; pass --overwrite: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    build_target = target.parent / f".{target.name}-import-{uuid.uuid4().hex}"
    started = time.monotonic()
    report: dict[str, object] = {
        "status": "running",
        "dataset": dataset,
        "archive": str(archive) if archive else None,
        "source_directory": str(source_dir) if source_dir else None,
        "target": str(target),
        "threads": threads,
        "buffer_pool_size": buffer_pool_size,
        "normalized_counts": {},
        "database_counts": {},
    }
    write_report(report_path, report)
    with tempfile.TemporaryDirectory(prefix=f"kuzu_ldbc_{dataset}_") as temporary:
        work_dir = Path(temporary)
        if source_dir is not None:
            source_root = locate_source_dir(source_dir, dataset)
            print(f"using extracted source {source_root}", flush=True)
        else:
            assert archive is not None
            print(f"extracting {archive} into {work_dir}", flush=True)
            source_root = extract_archive(archive, work_dir, dataset)
        preflight_source(source_root, dataset)
        print(f"source preflight OK: {source_root}", flush=True)

        normalized = work_dir / "_kuzu_normalized"
        normalized.mkdir()
        message_dates: dict[int, str] | None = {} if dataset == "ic" else None
        normalized_nodes: dict[str, Path] = {}
        for table, relative in NODE_SOURCES[dataset].items():
            output = normalized / f"node-{table}.csv"
            hook = None
            if message_dates is not None and table in {"COMMENT", "POST"}:
                def remember(row: list[str], dates: dict[int, str] = message_dates) -> None:
                    dates[int(row[0])] = row[1] if table == "COMMENT" else row[2]
                hook = remember
            count = normalize_node(data_files(source_root / relative), output, NODE_COLUMNS[table], hook)
            normalized_nodes[table] = output
            report["normalized_counts"][table] = count
            print(f"normalized node {table}: {count}", flush=True)

        rel_specs = IC_REL_SOURCES if dataset == "ic" else BI_REL_SOURCES
        normalized_rels: list[tuple[RelSource, Path]] = []
        for index, spec in enumerate(rel_specs):
            output = normalized / f"rel-{index:02d}-{spec.table}-{spec.from_table}-{spec.to_table}.csv"
            count = normalize_rel(data_files(source_root / spec.source), output, spec, message_dates)
            normalized_rels.append((spec, output))
            report["normalized_counts"][f"{spec.table}:{spec.from_table}->{spec.to_table}"] = count
            print(f"normalized edge {spec.table} {spec.from_table}->{spec.to_table}: {count}", flush=True)
        message_dates = None

        import kuzu

        report["kuzu_version"] = kuzu.__version__

        try:
            db = kuzu.Database(str(build_target), buffer_pool_size=buffer_pool_size)
            conn = kuzu.Connection(db, num_threads=threads)
            create_schema(conn, dataset)
            for table, path in normalized_nodes.items():
                conn.execute(f"COPY {table} FROM '{path}' (HEADER=true, DELIM='|')")
                print(f"imported node {table}", flush=True)
            for spec, path in normalized_rels:
                conn.execute(
                    f"COPY {spec.table} FROM '{path}' "
                    f"(HEADER=true, DELIM='|', FROM='{spec.from_table}', TO='{spec.to_table}')"
                )
                print(f"imported edge {spec.table} {spec.from_table}->{spec.to_table}", flush=True)
            report["database_counts"] = validate_counts(
                conn,
                dataset,
                aggregate_normalized_counts(report["normalized_counts"]),
            )
            del conn
            del db
            publish(build_target, target, overwrite)
            report["status"] = "completed"
            print(f"import complete: {target}", flush=True)
        except Exception as exc:
            report["status"] = "failed"
            report["error"] = f"{type(exc).__name__}: {exc}"
            if build_target.exists():
                report["partial_database"] = str(build_target)
                print(f"partial database retained for diagnosis: {build_target}", flush=True)
            raise
        finally:
            report["elapsed_seconds"] = round(time.monotonic() - started, 6)
            write_report(report_path, report)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dataset", choices=sorted(DEFAULT_ARCHIVES))
    parser.add_argument("--archive", type=Path, default=None)
    parser.add_argument("--source-dir", type=Path, default=None)
    parser.add_argument("--target", type=Path, default=None)
    parser.add_argument("--report", type=Path, default=None)
    parser.add_argument("--threads", type=int, default=os.cpu_count() or 1)
    parser.add_argument("--buffer-pool-size", type=int, default=0, help="Buffer pool bytes; 0 uses Kuzu's default.")
    parser.add_argument("--overwrite", action="store_true")
    args = parser.parse_args()
    if args.threads < 1:
        parser.error("--threads must be at least 1")
    if args.buffer_pool_size < 0:
        parser.error("--buffer-pool-size must be nonnegative")
    if args.archive is not None and args.source_dir is not None:
        parser.error("--archive and --source-dir are mutually exclusive")
    timestamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    report = args.report or (
        DEFAULT_LOG_ROOT
        / dt.date.today().isoformat()
        / f"{args.dataset}-sf1-import-{timestamp}.json"
    )
    import_dataset(
        args.dataset,
        args.archive if args.archive is not None else None,
        (
            None
            if args.archive is not None
            else args.source_dir or DEFAULT_SOURCE_DIRS[args.dataset]
        ),
        args.target or DEFAULT_TARGETS[args.dataset],
        args.overwrite,
        report,
        args.threads,
        args.buffer_pool_size,
    )
    print(f"wrote {report}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
