#!/usr/bin/env python3

import argparse
import csv
import shutil
import sys
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[5]
PYTHON_BIND = REPO_ROOT / "tools" / "python_bind"
sys.path.insert(0, str(PYTHON_BIND))

from neug.database import Database  # noqa: E402


SAMPLE_DIR = Path(__file__).resolve().parent
QUERY_TEMPLATE = SAMPLE_DIR / "export_message_replyof_depths.cypher"


def cypher_string(value: str) -> str:
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def build_database(db_dir: Path, depth: int) -> None:
    shutil.rmtree(db_dir, ignore_errors=True)
    db_dir.parent.mkdir(parents=True, exist_ok=True)

    db = Database(str(db_dir), "w")
    conn = db.connect()
    try:
        conn.execute("CREATE NODE TABLE POST(id INT64, title STRING, PRIMARY KEY(id));")
        conn.execute("CREATE NODE TABLE COMMENT(id INT64, body STRING, PRIMARY KEY(id));")
        conn.execute(
            "CREATE REL TABLE REPLYOF(FROM COMMENT TO COMMENT, FROM COMMENT TO POST);"
        )

        conn.execute("CREATE (post:POST {id: 0, title: 'root-post'});")
        for comment_id in range(1, depth + 1):
            conn.execute(
                "CREATE (comment:COMMENT "
                f"{{id: {comment_id}, body: {cypher_string(f'comment-{comment_id}')}}});"
            )

        conn.execute(
            "MATCH (comment:COMMENT {id: 1}), (post:POST {id: 0}) "
            "CREATE (comment)-[:REPLYOF]->(post);"
        )
        for comment_id in range(2, depth + 1):
            parent_id = comment_id - 1
            conn.execute(
                f"MATCH (comment:COMMENT {{id: {comment_id}}}), "
                f"(parent:COMMENT {{id: {parent_id}}}) "
                "CREATE (comment)-[:REPLYOF]->(parent);"
            )

        conn.execute("CHECKPOINT;")
    finally:
        conn.close()
        db.close()


def export_depths(db_dir: Path, out_csv: Path) -> None:
    out_csv.parent.mkdir(parents=True, exist_ok=True)
    out_csv.unlink(missing_ok=True)

    query = QUERY_TEMPLATE.read_text(encoding="utf-8").replace(
        "__OUTPUT_CSV__", str(out_csv)
    )

    db = Database(str(db_dir), "w")
    conn = db.connect()
    try:
        conn.execute(query)
        conn.execute("CHECKPOINT;")
    finally:
        conn.close()
        db.close()


def validate_csv(out_csv: Path, expected_depth: int) -> None:
    with out_csv.open(newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))

    if len(rows) != expected_depth + 1:
        raise RuntimeError(
            f"Expected {expected_depth + 1} rows, got {len(rows)} in {out_csv}"
        )

    max_depth = max(int(row["replyOfLength"]) for row in rows)
    if max_depth != expected_depth:
        raise RuntimeError(
            f"Expected max replyOfLength {expected_depth}, got {max_depth}"
        )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Build a tiny REPLYOF chain database and export message-to-post depths."
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=REPO_ROOT / "build" / "replyof-depth-sample-db",
        help="Output database directory.",
    )
    parser.add_argument(
        "--out-csv",
        type=Path,
        default=REPO_ROOT / "build" / "replyof-message-depths.csv",
        help="CSV path for exported message-to-post depths.",
    )
    parser.add_argument(
        "--depth",
        type=int,
        default=35,
        help="Length of the deepest COMMENT -[:REPLYOF]-> ... -> POST chain.",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    if args.depth <= 30:
        raise ValueError("--depth must be greater than 30 for this regression sample.")

    build_database(args.db, args.depth)
    export_depths(args.db, args.out_csv)
    validate_csv(args.out_csv, args.depth)

    print(f"Database: {args.db}")
    print(f"CSV: {args.out_csv}")
    print(f"Rows: {args.depth + 1}")
    print(f"Max replyOfLength: {args.depth}")


if __name__ == "__main__":
    main()
