#!/usr/bin/env python3
"""Prepare NeuG-only IC CSV derivatives without modifying the source dataset."""

from __future__ import annotations

import argparse
import json
import shutil
from pathlib import Path

import duckdb


def sql_path(path: Path) -> str:
    return str(path).replace("'", "''")


def row_count(connection: duckdb.DuckDBPyConnection, path: Path) -> int:
    return int(
        connection.execute(
            f"SELECT count(*) FROM read_csv('{sql_path(path)}', delim='|', header=true, all_varchar=true)"
        ).fetchone()[0]
    )


def prepare_message(
    connection: duckdb.DuckDBPyConnection,
    source_dynamic: Path,
    target_dynamic: Path,
    message: str,
) -> dict[str, object]:
    lower = message.lower()
    id_column = f"{message}.id"
    message_path = source_dynamic / f"{lower}_0_0.csv"
    creator_path = source_dynamic / f"{lower}_hasCreator_person_0_0.csv"
    reordered_path = target_dynamic / f"{lower}_0_0.csv.rod"
    dated_creator_path = target_dynamic / f"{lower}_hasCreator_person_0_0.csv.creation_date"
    message_sql = sql_path(message_path)
    creator_sql = sql_path(creator_path)
    reordered_sql = sql_path(reordered_path)
    dated_sql = sql_path(dated_creator_path)
    connection.execute(
        f"""
        COPY (
          SELECT message.*
          FROM read_csv('{message_sql}', delim='|', header=true, all_varchar=true) AS message
          JOIN read_csv('{creator_sql}', delim='|', header=true, all_varchar=true) AS creator
            ON message.id = creator."{id_column}"
          ORDER BY CAST(creator."Person.id" AS BIGINT), CAST(message.id AS BIGINT)
        ) TO '{reordered_sql}' (FORMAT CSV, DELIMITER '|', HEADER true)
        """
    )
    connection.execute(
        f"""
        COPY (
          SELECT creator.*, message.creationDate
          FROM read_csv('{creator_sql}', delim='|', header=true, all_varchar=true) AS creator
          JOIN read_csv('{message_sql}', delim='|', header=true, all_varchar=true) AS message
            ON message.id = creator."{id_column}"
          ORDER BY CAST(creator."{id_column}" AS BIGINT)
        ) TO '{dated_sql}' (FORMAT CSV, DELIMITER '|', HEADER true)
        """
    )
    message_rows = row_count(connection, message_path)
    creator_rows = row_count(connection, creator_path)
    reordered_rows = row_count(connection, reordered_path)
    dated_rows = row_count(connection, dated_creator_path)
    if message_rows != creator_rows or message_rows != reordered_rows or creator_rows != dated_rows:
        raise RuntimeError(
            f"{message} row mismatch: message={message_rows}, creator={creator_rows}, "
            f"reordered={reordered_rows}, dated_creator={dated_rows}"
        )
    return {
        "message": message,
        "message_rows": message_rows,
        "creator_rows": creator_rows,
        "reordered": str(reordered_path),
        "dated_creator": str(dated_creator_path),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--target", type=Path, required=True)
    parser.add_argument("--threads", type=int, default=32)
    args = parser.parse_args()
    source = args.source.expanduser().resolve()
    target = args.target.expanduser().resolve()
    if args.threads < 1:
        parser.error("--threads must be positive")
    for required in (source / "static", source / "dynamic"):
        if not required.is_dir():
            parser.error(f"missing source directory: {required}")
    if target.exists():
        parser.error(f"target already exists: {target}")
    target.mkdir(parents=True)
    (target / "static").symlink_to(source / "static", target_is_directory=True)
    target_dynamic = target / "dynamic"
    target_dynamic.mkdir()
    for path in sorted((source / "dynamic").iterdir()):
        (target_dynamic / path.name).symlink_to(path)
    for path in sorted(source.iterdir()):
        if path.name not in {"static", "dynamic"}:
            (target / path.name).symlink_to(path)

    temporary = target.parent / f".{target.name}-duckdb-tmp"
    temporary.mkdir()
    connection = duckdb.connect(database=":memory:")
    try:
        connection.execute(f"SET threads={args.threads}")
        connection.execute(f"SET temp_directory='{sql_path(temporary)}'")
        results = [
            prepare_message(connection, source / "dynamic", target_dynamic, message)
            for message in ("Post", "Comment")
        ]
    except Exception:
        shutil.rmtree(target, ignore_errors=True)
        raise
    finally:
        connection.close()
        shutil.rmtree(temporary, ignore_errors=True)
    metadata = {
        "format_version": 1,
        "source": str(source),
        "target": str(target),
        "threads": args.threads,
        "derivatives": results,
    }
    (target / "neug-preparation-metadata.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(f"prepared NeuG IC input: {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
