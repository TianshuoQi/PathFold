#!/usr/bin/env python3
"""Reconstruct social transactions from LDBC composite-projected-fk CSV streams.

Only Python's standard library is required. Input files are read in place,
including gzip members; generated files always go to a separate directory.
"""

import os
import argparse
import collections
import csv
import datetime
import gzip
import hashlib
import heapq
import itertools
import json
from pathlib import Path
import shutil


DEFAULT_DATASET = Path(os.environ.get("PATHFOLD_DATA_DIR", "data")) / "datasets/bi-sf10-composite-projected-fk"
SCHEMA = Path(__file__).resolve().parents[1] / "resources/ldbc/configs/graph-bi.yaml"
VERTICES = {
    "Place": "PLACE",
    "Person": "PERSON",
    "Comment": "COMMENT",
    "Post": "POST",
    "Forum": "FORUM",
    "Organisation": "ORGANISATION",
    "TagClass": "TAGCLASS",
    "Tag": "TAG",
}
# Source directory -> (source label, relation label, destination label).
# Do not use *_reordered directories: they duplicate the original rows.
EDGES = {
    "Comment_hasCreator_Person": ("COMMENT", "HASCREATOR", "PERSON"),
    "Post_hasCreator_Person": ("POST", "HASCREATOR", "PERSON"),
    "Comment_hasTag_Tag": ("COMMENT", "HASTAG", "TAG"),
    "Post_hasTag_Tag": ("POST", "HASTAG", "TAG"),
    "Forum_hasTag_Tag": ("FORUM", "HASTAG", "TAG"),
    "Comment_replyOf_Comment": ("COMMENT", "REPLYOF", "COMMENT"),
    "Comment_replyOf_Post": ("COMMENT", "REPLYOF", "POST"),
    "Forum_containerOf_Post": ("FORUM", "CONTAINEROF", "POST"),
    "Forum_hasMember_Person": ("FORUM", "HASMEMBER", "PERSON"),
    "Forum_hasModerator_Person": ("FORUM", "HASMODERATOR", "PERSON"),
    "Person_hasInterest_Tag": ("PERSON", "HASINTEREST", "TAG"),
    "Person_isLocatedIn_City": ("PERSON", "ISLOCATEDIN", "PLACE"),
    "Comment_isLocatedIn_Country": ("COMMENT", "ISLOCATEDIN", "PLACE"),
    "Post_isLocatedIn_Country": ("POST", "ISLOCATEDIN", "PLACE"),
    "Person_knows_Person": ("PERSON", "KNOWS", "PERSON"),
    "Person_likes_Comment": ("PERSON", "LIKES", "COMMENT"),
    "Person_likes_Post": ("PERSON", "LIKES", "POST"),
    "Person_workAt_Company": ("PERSON", "WORKAT", "ORGANISATION"),
    "Person_studyAt_University": ("PERSON", "STUDYAT", "ORGANISATION"),
    "Place_isPartOf_Place": ("PLACE", "ISPARTOF", "PLACE"),
    "Tag_hasType_TagClass": ("TAG", "HASTYPE", "TAGCLASS"),
    "TagClass_isSubclassOf_TagClass": ("TAGCLASS", "ISSUBCLASSOF", "TAGCLASS"),
    "Organisation_isLocatedIn_Place": (
        "ORGANISATION",
        "ORGANISATION_ISLOCATEDIN",
        "PLACE",
    ),
}
ENTITY_KINDS = {
    "PERSON": "create_person",
    "FORUM": "create_forum",
    "POST": "create_post",
    "COMMENT": "create_comment",
}
EDGE_KINDS = {
    "KNOWS": "friendship",
    "HASMEMBER": "forum_membership",
    "LIKES": "like",
}


def dump_line(stream, value):
    stream.write(json.dumps(value, ensure_ascii=False, separators=(",", ":")) + "\n")


def dataset_root(path):
    for candidate in (path, path / "graphs/csv/bi/composite-projected-fk"):
        if all(
            (candidate / part).is_dir()
            for part in ("initial_snapshot", "inserts", "deletes")
        ):
            return candidate.resolve()
    raise ValueError(f"Not a composite-projected-fk dataset: {path}")


def csv_rows(path):
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt", encoding="utf-8", newline="") as stream:
        reader = csv.reader(stream, delimiter="|")
        header = next(reader, None)
        if not header or len(header) != len(set(header)):
            raise ValueError(f"Missing/duplicate CSV header: {path}")
        for row in reader:
            if len(row) != len(header):
                raise ValueError(f"Invalid CSV row: {path}:{reader.line_num}")
            yield header, row, reader.line_num


def operation(table, header, row, action, source):
    values = dict(zip(header, row))
    op = {"op": action + ("_vertex" if table in VERTICES else "_edge")}
    if table in VERTICES:
        op.update(label=VERTICES[table], id=int(values.pop("id")))
    else:
        src_label, edge, dst_label = EDGES[table]
        keys = [
            name
            for name in header
            if name not in ("creationDate", "deletionDate", "classYear", "workFrom")
        ]
        if len(keys) != 2:
            raise ValueError(f"Cannot resolve endpoints for {table}: {header}")
        op.update(
            src_label=src_label,
            label=edge,
            dst_label=dst_label,
            src=int(values.pop(keys[0])),
            dst=int(values.pop(keys[1])),
        )
    values.pop("deletionDate", None)
    if action == "insert":
        op["properties"] = values
    op["source"] = source
    return op


def endpoints(op):
    if op["op"].endswith("_vertex"):
        return ((op["label"], op["id"]),)
    return ((op["src_label"], op["src"]), (op["dst_label"], op["dst"]))


def owned_vertex(op):
    if op["label"] == "CONTAINEROF":
        return op["dst_label"], op["dst"]
    if op["label"] not in EDGE_KINDS:
        return op["src_label"], op["src"]
    return None


def standalone_kind(op):
    relation = op["label"]
    if relation not in EDGE_KINDS:
        raise ValueError(f"Orphan structural edge, missing its entity event: {op}")
    suffix = EDGE_KINDS[relation]
    if relation == "LIKES":
        suffix += "_" + op["dst_label"].lower()
    return ("add_" if op["op"].startswith("insert") else "remove_") + suffix


def validate_creation(ops):
    vertex = ops[0]
    counts = collections.Counter(op["label"] for op in ops[1:])
    required = {
        "PERSON": {"ISLOCATEDIN": 1},
        "FORUM": {"HASMODERATOR": 1},
        "POST": {"HASCREATOR": 1, "ISLOCATEDIN": 1, "CONTAINEROF": 1},
        "COMMENT": {"HASCREATOR": 1, "ISLOCATEDIN": 1, "REPLYOF": 1},
    }[vertex["label"]]
    for relation, expected in required.items():
        if counts[relation] != expected:
            raise ValueError(
                f"Incomplete {vertex['label']} creation: "
                f"{vertex['id']} requires {relation}={expected}, "
                f"got {counts[relation]}"
            )


def group_timestamp(timestamp, records):
    """Recover atomic operations without merging unrelated same-time events.

    Insert ownership follows the SNB entity-creation operations. Delete rows
    have no request ID: connected components of *deleted vertices*, connected
    by same-time deleted relationships, define the inferred cascade boundary.
    Shared surviving endpoints never merge independent deletions.
    """
    inserted = {endpoints(op)[0]: [op] for op in records if op["op"] == "insert_vertex"}
    deleted = {endpoints(op)[0]: op for op in records if op["op"] == "delete_vertex"}
    if len(inserted) + len(deleted) != sum(
        op["op"].endswith("_vertex") for op in records
    ):
        raise ValueError(f"Duplicate entity event at {timestamp}")
    parents = {key: key for key in deleted}

    def find(key):
        while key != parents[key]:
            parents[key] = parents[parents[key]]
            key = parents[key]
        return key

    for op in records:
        if op["op"] == "delete_edge":
            a, b = endpoints(op)
            if a in deleted and b in deleted:
                parents[find(b)] = find(a)
    cascades = collections.defaultdict(list)
    for key, op in deleted.items():
        cascades[find(key)].append(op)
    standalone = []
    for op in records:
        if op["op"] == "insert_edge":
            owner = owned_vertex(op)
            if owner is not None:
                if owner not in inserted:
                    raise ValueError(f"Missing creation event at {timestamp}: {op}")
                inserted[owner].append(op)
            else:
                standalone.append((standalone_kind(op), [op]))
        elif op["op"] == "delete_edge":
            owners = [key for key in endpoints(op) if key in deleted]
            if owners:
                cascades[find(owners[0])].append(op)
            else:
                standalone.append((standalone_kind(op), [op]))
    groups = []
    for key, ops in sorted(inserted.items()):
        validate_creation(ops)
        groups.append((ENTITY_KINDS[key[0]], ops))
    for ops in cascades.values():
        nodes = [op for op in ops if op["op"] == "delete_vertex"]
        labels = {op["label"] for op in nodes}
        root = next(
            label for label in ("PERSON", "FORUM", "POST", "COMMENT") if label in labels
        )
        kind = {
            "PERSON": "delete_person",
            "FORUM": "delete_forum",
            "POST": "delete_post_thread",
            "COMMENT": "delete_comment_thread",
        }[root]
        # Explicit edge removals precede detach-deleting vertices.
        ops.sort(
            key=lambda op: (op["op"] == "delete_vertex", endpoints(op), op["label"])
        )
        groups.append((kind, ops))
    groups.extend(standalone)

    # Dependency order for rare exact-time ties; independent events use stable IDs.
    priority = {
        "create_person": 0,
        "create_forum": 1,
        "create_post": 2,
        "create_comment": 3,
    }
    groups.sort(
        key=lambda item: (
            item[0].startswith(("delete_", "remove_")),
            priority.get(item[0], 4),
            item[0],
            endpoints(item[1][0]),
        )
    )
    pending = list(groups)
    emitted_vertices = set()
    new_vertices = set(inserted)
    while pending:
        for index, (kind, ops) in enumerate(pending):
            creates = {endpoints(op)[0] for op in ops if op["op"] == "insert_vertex"}
            required = {
                key for op in ops if op["op"] == "insert_edge" for key in endpoints(op)
            } & new_vertices
            if required <= creates | emitted_vertices:
                emitted_vertices.update(creates)
                pending.pop(index)
                yield {"kind": kind, "event_time": timestamp, "operations": ops}
                break
        else:
            raise ValueError(f"Cyclic same-time insertion dependencies at {timestamp}")


def file_events(root, path, mode, table, inventory):
    previous = ""
    count = 0
    for header, row, line in csv_rows(path):
        field = "creationDate" if mode == "inserts" else "deletionDate"
        timestamp = row[header.index(field)]
        if timestamp < previous:
            raise ValueError(f"Unsorted update stream: {path}:{line}")
        if timestamp[:10] != path.parent.name.removeprefix("batch_id="):
            raise ValueError(f"Timestamp outside its batch partition: {path}:{line}")
        previous = timestamp
        count += 1
        inventory[str(path.relative_to(root))]["rows_read"] = count
        op = operation(
            table,
            header,
            row,
            mode[:-1],
            {"file": str(path.relative_to(root)), "line": line},
        )
        yield timestamp, op


def transactions(root, through_date, inventory):
    batches = collections.defaultdict(list)
    for mode in ("inserts", "deletes"):
        for table in sorted((root / mode / "dynamic").iterdir()):
            if not table.is_dir():
                continue
            if table.name not in VERTICES and table.name not in EDGES:
                raise ValueError(f"Unknown update table: {table}")
            for path in sorted(table.glob("batch_id=*/*.csv.gz")):
                day = path.parent.name.removeprefix("batch_id=")
                if through_date and day > through_date:
                    continue
                batches[day].append((path, mode, table.name))
    if not batches:
        raise ValueError("No gzip update streams found")
    for day, files in sorted(batches.items()):
        print(f"Reading event batch {day} ({len(files)} gzip files)", flush=True)
        streams = []
        for path, mode, table in files:
            inventory[str(path.relative_to(root))] = {
                "compressed_bytes": path.stat().st_size,
                "rows_read": 0,
            }
            streams.append(file_events(root, path, mode, table, inventory))
        try:
            merged = heapq.merge(*streams, key=lambda record: record[0])
            for timestamp, records in itertools.groupby(
                merged, key=lambda record: record[0]
            ):
                yield from group_timestamp(timestamp, [op for _, op in records])
        finally:
            for stream in streams:
                stream.close()


def snapshot_tables(root):
    for table in (*VERTICES, *EDGES):
        category = (
            "dynamic"
            if table.split("_")[0] in ("Person", "Post", "Comment", "Forum")
            else "static"
        )
        files = sorted((root / "initial_snapshot" / category / table).glob("*.csv"))
        if not files:
            raise ValueError(f"Initial snapshot table missing: {table}")
        yield table, files


def write_import_config(root, output):
    config = {
        "graph": "ldbc_snb",
        "loading_config": {
            "data_source": {
                "scheme": "file",
                "location": str(root / "initial_snapshot"),
            },
            "import_option": "init",
            "format": {"type": "csv", "metadata": {"delimiter": "|"}},
        },
        "vertex_mappings": [],
        "edge_mappings": [],
    }
    for table, files in snapshot_tables(root):
        with files[0].open(encoding="utf-8", newline="") as stream:
            header = next(csv.reader(stream, delimiter="|"))
        inputs = [str(path.relative_to(root / "initial_snapshot")) for path in files]
        if table in VERTICES:
            config["vertex_mappings"].append(
                {
                    "type_name": VERTICES[table],
                    "inputs": inputs,
                    "column_mappings": [
                        {"column": {"index": index, "name": name}, "property": name}
                        for index, name in enumerate(header)
                    ],
                }
            )
        else:
            src, edge, dst = EDGES[table]
            config["edge_mappings"].append(
                {
                    "type_triplet": {
                        "source_vertex": src,
                        "edge": edge,
                        "destination_vertex": dst,
                    },
                    "inputs": inputs,
                    "source_vertex_mappings": [
                        {"column": {"index": 0, "name": header[0]}}
                    ],
                    "destination_vertex_mappings": [
                        {"column": {"index": 1, "name": header[1]}}
                    ],
                    "column_mappings": [
                        {"column": {"index": index, "name": name}, "property": name}
                        for index, name in enumerate(header)
                        if index >= 2
                    ],
                }
            )
    # JSON is a YAML subset and is accepted by yaml-cpp/the existing bulk loader.
    (output / "import-full.yaml").write_text(json.dumps(config, indent=2) + "\n")


def write_fixture(root, output):
    """Project real initial rows needed by a continuous update-stream prefix.

    Include every initial edge incident to any deleted vertex, even when no
    corresponding delete stream exists (e.g. HASTAG, STUDYAT). Other initial
    edges are retained when both endpoints are touched by the workload.
    """
    wanted, inserted, deleted = set(), set(), set()
    with (output / "transactions.jsonl").open() as stream:
        for line in stream:
            for op in json.loads(line)["operations"]:
                wanted.update(endpoints(op))
                if op["op"] == "insert_vertex":
                    inserted.add(endpoints(op)[0])
                elif op["op"] == "delete_vertex":
                    deleted.add(endpoints(op)[0])
    initial_wanted = wanted - inserted
    required = set(initial_wanted)
    counts = collections.Counter()
    with (output / "fixture-edges.jsonl").open("w", encoding="utf-8") as out:
        for table, files in snapshot_tables(root):
            if table not in EDGES:
                continue
            src_label, _, dst_label = EDGES[table]
            print(f"Projecting initial edges: {table}", flush=True)
            for path in files:
                for header, row, line in csv_rows(path):
                    a, b = (src_label, int(row[0])), (dst_label, int(row[1]))
                    if (
                        (a in initial_wanted and b in initial_wanted)
                        or a in deleted
                        or b in deleted
                    ):
                        if a in inserted or b in inserted:
                            raise ValueError(
                                f"Update-created ID already exists in snapshot: {path}:{line}"
                            )
                        required.update((a, b))
                        dump_line(
                            out,
                            operation(
                                table,
                                header,
                                row,
                                "insert",
                                {"file": str(path.relative_to(root)), "line": line},
                            ),
                        )
                        counts[table] += 1
    missing = set(required)
    with (output / "fixture-vertices.jsonl").open("w", encoding="utf-8") as out:
        for table, files in snapshot_tables(root):
            if table not in VERTICES:
                continue
            label = VERTICES[table]
            print(f"Projecting initial vertices: {table}", flush=True)
            for path in files:
                for header, row, line in csv_rows(path):
                    key = (label, int(row[header.index("id")]))
                    if key in inserted:
                        raise ValueError(
                            f"Update-created ID already exists in snapshot: {key}"
                        )
                    if key in required:
                        if key not in missing:
                            raise ValueError(f"Duplicate snapshot vertex: {key}")
                        missing.remove(key)
                        dump_line(
                            out,
                            operation(
                                table,
                                header,
                                row,
                                "insert",
                                {"file": str(path.relative_to(root)), "line": line},
                            ),
                        )
                        counts[table] += 1
    if missing:
        raise ValueError(
            f"Unresolved snapshot dependencies ({len(missing)}): {sorted(missing)[:20]}"
        )
    return {
        "mode": "touched-subgraph-with-complete-delete-neighborhoods",
        "vertices": len(required),
        "rows_by_table": dict(sorted(counts.items())),
    }


def prepare(args):
    root = dataset_root(args.dataset)
    if args.output.exists():
        raise ValueError(
            f"Output already exists; choose a fresh directory: {args.output}"
        )
    args.output.mkdir(parents=True)
    shutil.copyfile(SCHEMA, args.output / "schema.yaml")
    write_import_config(root, args.output)
    inventory, counts, examples = {}, collections.Counter(), {}
    transaction_count = row_count = 0
    first = last = None
    events = transactions(root, args.through_date, inventory)
    try:
        with (args.output / "transactions.jsonl").open("w", encoding="utf-8") as out:
            for txn in events:
                transaction_count += 1
                txn["sequence"] = transaction_count
                txn["id"] = f"{transaction_count:012d}:{txn['kind']}"
                first = first or txn["event_time"]
                last = txn["event_time"]
                counts[txn["kind"]] += 1
                row_count += len(txn["operations"])
                examples.setdefault(txn["kind"], txn)
                dump_line(out, txn)
                if args.limit and transaction_count >= args.limit:
                    break
    finally:
        events.close()
    if not transaction_count:
        raise ValueError("No transactions generated")
    manifest = {
        "format_version": 1,
        "dataset": str(root),
        "schema": "schema.yaml",
        "transactions": transaction_count,
        "source_rows_emitted": row_count,
        "first_event_time": first,
        "last_event_time": last,
        "limit": args.limit,
        "through_date": args.through_date,
        "transactions_by_kind": dict(sorted(counts.items())),
        "delete_grouping": "same-time connected components of deleted vertices; inferred, not original request IDs",
        "source_files": inventory,
    }
    if args.fixture:
        manifest["fixture"] = write_fixture(root, args.output)
    digest = hashlib.sha256()
    with (args.output / "transactions.jsonl").open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    manifest["transactions_sha256"] = digest.hexdigest()
    (args.output / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
    )
    (args.output / "examples.json").write_text(
        json.dumps(examples, ensure_ascii=False, indent=2) + "\n"
    )
    print(
        json.dumps(
            {key: value for key, value in manifest.items() if key != "source_files"},
            ensure_ascii=False,
            indent=2,
        )
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="Continuous chronological prefix; 0 means all transactions",
    )
    parser.add_argument(
        "--through-date",
        help="Inclusive YYYY-MM-DD; always replay from the initial snapshot",
    )
    parser.add_argument(
        "--fixture",
        action="store_true",
        help="Also extract real initial rows for a bounded correctness run",
    )
    args = parser.parse_args()
    if args.limit < 0:
        parser.error("--limit must be nonnegative")
    if args.through_date:
        try:
            datetime.date.fromisoformat(args.through_date)
        except ValueError:
            parser.error("--through-date must be a valid YYYY-MM-DD date")
    prepare(args)


if __name__ == "__main__":
    main()
