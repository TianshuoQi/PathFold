#!/usr/bin/env python3

import argparse
import csv
import hashlib
import re
import subprocess
import tempfile
from pathlib import Path


DATETIME_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$"
)


def table_name(row_number: int, datetime: str) -> str:
    digest = hashlib.sha256(datetime.encode()).hexdigest()[:12].upper()
    return f"BI1_INDEX_{row_number}_{digest}"


def load_datetimes(path: Path, limit: int | None) -> list[tuple[int, str]]:
    with path.open(newline="") as stream:
        reader = csv.reader(stream, delimiter="|")
        header = next(reader, None)
        if not header:
            raise ValueError(f"empty parameter file: {path}")
        rows = []
        for row_number, row in enumerate(reader, start=1):
            if not row:
                continue
            datetime = row[0].strip()
            if not DATETIME_RE.fullmatch(datetime):
                raise ValueError(
                    f"invalid BI1 datetime at parameter row {row_number}: {datetime!r}"
                )
            rows.append((row_number, datetime))
            if limit is not None and len(rows) >= limit:
                break
    if not rows:
        raise ValueError(f"no BI1 parameter rows in: {path}")
    return rows


def render(template: str, values: list[str]) -> str:
    for value in values:
        marker = template.find("{}")
        if marker < 0:
            raise ValueError("too many template values")
        template = template[:marker] + value + template[marker + 2 :]
    if "{}" in template:
        raise ValueError("not enough template values")
    return template


def run_runner(runner: Path, db: Path, query_file: Path, access_mode: str) -> None:
    subprocess.run(
        [
            str(runner),
            "--db",
            str(db),
            "--query-file",
            str(query_file),
            "--access-mode",
            access_mode,
            "--checkpoint-on-close",
        ],
        check=True,
    )


def main() -> int:
    script_dir = Path(__file__).resolve().parent
    repo_root = script_dir.parents[4]
    parser = argparse.ArgumentParser(
        description="Build complete parameterized result indexes for LDBC BI1."
    )
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--param-file", type=Path, required=True)
    parser.add_argument("--limit", type=int)
    parser.add_argument(
        "--runner",
        type=Path,
        default=repo_root / "build/examples/cpp/query_runner",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        required=True,
        help="Directory for indexed query files and manifest.tsv.",
    )
    args = parser.parse_args()
    if args.limit is not None and args.limit <= 0:
        parser.error("--limit must be positive")

    rows = load_datetimes(args.param_file, args.limit)
    schema_template = (script_dir / "full_param_schema.cypher").read_text()
    build_template = (script_dir / "full_param_build.cypher").read_text()
    query_template = (script_dir / "full_param.cypher").read_text()

    args.output_dir.mkdir(parents=True, exist_ok=True)
    schemas = []
    builds = []
    manifest_rows = ["param_row\tdatetime\tindex_table\tquery_file"]
    for row_number, datetime in rows:
        table = table_name(row_number, datetime)
        query_path = args.output_dir / f"bi1-{row_number}.cypher"
        query_path.write_text(render(query_template, [table]))
        schemas.append(render(schema_template, [table, table]))
        builds.append(render(build_template, [table, datetime, datetime]))
        manifest_rows.append(
            f"{row_number}\t{datetime}\t{table}\t{query_path.resolve()}"
        )

    (args.output_dir / "manifest.tsv").write_text("\n".join(manifest_rows) + "\n")
    with tempfile.TemporaryDirectory(prefix="bi1-index-") as tmp:
        tmp_dir = Path(tmp)
        schema_file = tmp_dir / "schema.cypher"
        build_file = tmp_dir / "build.cypher"
        schema_file.write_text("\n".join(schemas))
        build_file.write_text("\n".join(builds))
        run_runner(args.runner.resolve(), args.db.resolve(), schema_file, "schema")
        run_runner(args.runner.resolve(), args.db.resolve(), build_file, "update")

    print(f"Built {len(rows)} BI1 parameter indexes")
    print(f"Manifest: {(args.output_dir / 'manifest.tsv').resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
