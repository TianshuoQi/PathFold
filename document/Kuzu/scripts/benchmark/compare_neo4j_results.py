#!/usr/bin/env python3
"""Compare Kuzu result CSV rows with Neo4j baseline details.csv rows."""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import re
from collections import defaultdict
from pathlib import Path
from typing import Any


RESULT_KEY_ALIASES = {
    "bi2": {"tag.name": "name"},
    "bi3": {
        "forum.id": "forumId",
        "forum.title": "forumTitle",
        "forum.creationDate": "forumCreationDate",
        "person.id": "personId",
    },
    "bi4": {
        "person.id": "personId",
        "person.firstName": "personFirstName",
        "person.lastName": "personLastName",
        "person.creationDate": "personCreationDate",
    },
    "bi5": {"person.id": "personId"},
    "bi6": {"person1.id": "personId"},
    "bi7": {"relatedTag.name": "name"},
    "bi8": {"person.id": "personId"},
    "bi9": {
        "person.id": "personId",
        "person.firstName": "personFirstName",
        "person.lastName": "personLastName",
    },
    "bi10": {
        "expertCandidatePerson.id": "personId",
        "tag.name": "tagName",
    },
    "bi13": {"zombie.id": "zombieId"},
    "bi14": {
        "top.person1Id": "person1Id",
        "top.person2Id": "person2Id",
        "city1.name": "cityName",
        "top.score": "score",
    },
    "bi16": {"person1.id": "personId"},
    "bi17": {"person1.id": "personId"},
}


def canonical_query(value: str) -> str:
    name = Path(value).stem
    match = re.fullmatch(r"interactive-complex-(\d+)", name)
    if match:
        return f"ic{int(match.group(1))}"
    match = re.fullmatch(r"(?:bi-?|ic)(\d+)", name)
    if match:
        prefix = "bi" if name.startswith("bi") else "ic"
        return f"{prefix}{int(match.group(1))}"
    return name


def load_json(value: str, source: str) -> Any:
    try:
        return json.loads(value)
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid JSON in {source}: {exc}") from exc


def numeric_string_normalize(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: numeric_string_normalize(item) for key, item in value.items()}
    if isinstance(value, list):
        return [numeric_string_normalize(item) for item in value]
    if isinstance(value, str) and re.fullmatch(r"-?\d+", value):
        return int(value)
    if isinstance(value, str) and re.fullmatch(r"-?(?:\d+\.\d*|\d*\.\d+)", value):
        return float(value)
    return value


def epoch_millis(value: str) -> int:
    normalized = value.replace("Z", "+00:00")
    # Neo4j may serialize nanosecond precision while Python 3.10's
    # datetime.fromisoformat accepts at most microseconds.
    normalized = re.sub(
        r"(\.\d{6})\d+(?=(?:[+-]\d{2}:\d{2})?$)",
        r"\1",
        normalized,
    )
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", normalized):
        parsed = dt.datetime.combine(dt.date.fromisoformat(normalized), dt.time(), tzinfo=dt.timezone.utc)
    else:
        parsed = dt.datetime.fromisoformat(normalized)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        else:
            parsed = parsed.astimezone(dt.timezone.utc)
    return round(parsed.timestamp() * 1000)


def ldbc_result_normalize(value: Any, key: str = "", collection_depth: int = 0) -> Any:
    if isinstance(value, dict):
        return {name: ldbc_result_normalize(item, name, 0) for name, item in value.items()}
    if isinstance(value, list):
        normalized = [
            ldbc_result_normalize(item, key, collection_depth + 1)
            for item in value
        ]
        if key in {"friendUniversities", "friendCompanies"} and collection_depth == 0:
            normalized = [
                item
                for item in normalized
                if not (
                    isinstance(item, list)
                    and (not item or all(part is None for part in item))
                )
            ]
            normalized.sort(
                key=lambda item: json.dumps(
                    item,
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                )
            )
        return normalized
    if value is None and key in {"friendUniversities", "friendCompanies"} and collection_depth == 0:
        return []
    if isinstance(value, str) and key.endswith(("Emails", "Languages")) and collection_depth == 0:
        return [item for item in value.split(";") if item]
    if isinstance(value, str) and key.endswith(("Date", "Birthday")):
        try:
            return epoch_millis(value)
        except ValueError:
            pass
    return numeric_string_normalize(value)


def result_key_normalize(value: Any, query: str) -> Any:
    aliases = RESULT_KEY_ALIASES.get(query, {})
    if isinstance(value, dict):
        return {
            aliases.get(key, key): result_key_normalize(item, query)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [result_key_normalize(item, query) for item in value]
    return value


def normalized_result(value: Any, query: str) -> Any:
    return ldbc_result_normalize(result_key_normalize(value, query))


def top_level_row_multiset(value: Any, query: str) -> list[str] | Any:
    """Canonicalize only the top-level result row order.

    This is diagnostic rather than a replacement for strict comparison.  LDBC
    queries that do not specify a complete tie-break order may return equal-key
    rows in a different order across engines.
    """
    normalized = normalized_result(value, query)
    if not isinstance(normalized, list):
        return normalized
    return sorted(
        json.dumps(item, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        for item in normalized
    )


def parameter_identity(parameters: dict[str, Any], fallback_index: str) -> tuple[str, ...]:
    if "_source_file" not in parameters:
        return ("index", fallback_index)
    return (
        "source",
        str(parameters.get("_param_query", "")),
        str(parameters.get("_source_file", "")),
        str(parameters.get("_source_line", "")),
        str(parameters.get("_sample_index", "")),
    )


def read_kuzu_csv(path: Path) -> list[dict[str, str]]:
    """Read both current RFC 4180 CSVs and legacy single-quoted exports."""
    errors: list[str] = []
    for quotechar in ('"', "'"):
        with path.open("r", encoding="utf-8", newline="") as handle:
            rows = list(csv.DictReader(handle, quotechar=quotechar, escapechar="\\"))
        if rows and all(None not in row for row in rows):
            return rows
        errors.append(f"quotechar={quotechar!r}")
    raise ValueError(f"could not parse Kuzu CSV {path} ({', '.join(errors)})")


def load_kuzu(
    path: Path,
    phase: str,
    selected_queries: set[str] | None = None,
) -> dict[tuple[str, ...], dict[str, Any]]:
    if path.suffix == ".jsonl":
        return load_kuzu_checkpoint(path, phase, selected_queries)
    rows: dict[tuple[str, ...], dict[str, Any]] = {}
    for row in read_kuzu_csv(path):
        if row["phase"] != phase:
            continue
        query = canonical_query(row["query"])
        if selected_queries is not None and query not in selected_queries:
            continue
        parameters = load_json(row["parameters"], f"{path}:parameters")
        key = (
            query,
            row["phase"],
            row["iteration"],
            *parameter_identity(parameters, row["parameter_index"]),
        )
        rows[key] = {
            "status": "OK",
            "seconds": row["time_seconds"],
            "result": load_json(row["results"], f"{path}:results"),
            "parameters": parameters,
        }
    return rows


def load_kuzu_checkpoint(
    path: Path,
    phase: str,
    selected_queries: set[str] | None = None,
) -> dict[tuple[str, ...], dict[str, Any]]:
    rows: dict[tuple[str, ...], dict[str, Any]] = {}
    with path.open("r", encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, start=1):
            event = load_json(line, f"{path}:{line_number}")
            if event.get("event") != "result":
                continue
            row = event["result"]
            if row.get("phase") != phase:
                continue
            query = canonical_query(row["query"])
            if selected_queries is not None and query not in selected_queries:
                continue
            parameters = row["display_params"]
            key = (
                query,
                row["phase"],
                str(row["iteration"]),
                *parameter_identity(parameters, str(row["param_row"])),
            )
            rows[key] = {
                "status": row["status"],
                "seconds": row["seconds"],
                "result": row.get("rows", []),
                "parameters": parameters,
            }
    return rows


def load_neo4j(
    path: Path,
    phase: str,
    selected_queries: set[str] | None = None,
) -> dict[tuple[str, ...], dict[str, Any]]:
    rows: dict[tuple[str, ...], dict[str, Any]] = {}
    with path.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle, delimiter="|")
        for row in reader:
            if row["phase"] != phase:
                continue
            query = canonical_query(row["query"])
            if selected_queries is not None and query not in selected_queries:
                continue
            parameters = load_json(row["parameters"], f"{path}:parameters")
            key = (
                query,
                row["phase"],
                row["iteration"],
                *parameter_identity(parameters, row["param_index"]),
            )
            rows[key] = {
                "status": row["status"],
                "seconds": row["time_seconds"],
                "result": load_json(row["result_preview"], f"{path}:result_preview"),
                "parameters": parameters,
            }
    return rows


def key_text(key: tuple[str, ...]) -> str:
    return "|".join(key)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--kuzu",
        type=Path,
        required=True,
        help="Kuzu *-results.csv or durable *-checkpoint.jsonl",
    )
    parser.add_argument("--neo4j", type=Path, required=True, help="Neo4j details.csv")
    parser.add_argument("--phase", default="performance")
    parser.add_argument(
        "--queries",
        default=None,
        help="optional comma-separated query filter, e.g. ic1,ic2 or bi16,bi17",
    )
    parser.add_argument("--out", type=Path, default=None, help="optional comparison CSV")
    parser.add_argument(
        "--mismatch-out",
        type=Path,
        default=None,
        help="optional JSON containing parameters and result payloads for mismatched rows",
    )
    parser.add_argument(
        "--summary-only",
        action="store_true",
        help="print aggregate and per-query counts without one line per parameter row",
    )
    args = parser.parse_args()

    selected_queries = None
    if args.queries:
        selected_queries = {
            canonical_query(item.strip())
            for item in args.queries.split(",")
            if item.strip()
        }
        if not selected_queries:
            parser.error("--queries did not contain any query name")

    kuzu_rows = load_kuzu(args.kuzu, args.phase, selected_queries)
    neo4j_rows = load_neo4j(args.neo4j, args.phase, selected_queries)
    keys = sorted(set(kuzu_rows) | set(neo4j_rows))
    output = []
    for key in keys:
        kuzu_row = kuzu_rows.get(key)
        neo4j_row = neo4j_rows.get(key)
        both_ok = bool(
            kuzu_row
            and neo4j_row
            and kuzu_row["status"] == "OK"
            and neo4j_row["status"] == "OK"
        )
        strict_equal = bool(
            both_ok and kuzu_row["result"] == neo4j_row["result"]
        )
        numeric_equal = bool(
            both_ok
            and numeric_string_normalize(kuzu_row["result"])
            == numeric_string_normalize(neo4j_row["result"])
        )
        ldbc_equal = bool(
            both_ok
            and normalized_result(kuzu_row["result"], key[0])
            == normalized_result(neo4j_row["result"], key[0])
        )
        multiset_equal = bool(
            both_ok
            and top_level_row_multiset(kuzu_row["result"], key[0])
            == top_level_row_multiset(neo4j_row["result"], key[0])
        )
        output.append(
            {
                "identity": key_text(key),
                "query": key[0],
                "kuzu_present": kuzu_row is not None,
                "neo4j_present": neo4j_row is not None,
                "kuzu_seconds": kuzu_row["seconds"] if kuzu_row else "",
                "neo4j_seconds": neo4j_row["seconds"] if neo4j_row else "",
                "strict_equal": strict_equal,
                "numeric_string_equal": numeric_equal,
                "ldbc_representation_equal": ldbc_equal,
                "ldbc_row_multiset_equal": multiset_equal,
            }
        )

    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        with args.out.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(output[0]) if output else ["identity"])
            writer.writeheader()
            writer.writerows(output)

    if args.mismatch_out is not None:
        mismatches = []
        for row, key in zip(output, keys, strict=True):
            if row["ldbc_representation_equal"]:
                continue
            kuzu_row = kuzu_rows.get(key)
            neo4j_row = neo4j_rows.get(key)
            mismatches.append(
                {
                    **row,
                    "parameters": (kuzu_row or neo4j_row or {}).get("parameters"),
                    "kuzu_result": kuzu_row["result"] if kuzu_row else None,
                    "neo4j_result": neo4j_row["result"] if neo4j_row else None,
                    "kuzu_ldbc_normalized": (
                        normalized_result(kuzu_row["result"], key[0]) if kuzu_row else None
                    ),
                    "neo4j_ldbc_normalized": (
                        normalized_result(neo4j_row["result"], key[0]) if neo4j_row else None
                    ),
                }
            )
        args.mismatch_out.parent.mkdir(parents=True, exist_ok=True)
        args.mismatch_out.write_text(
            json.dumps(mismatches, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    strict = sum(row["strict_equal"] for row in output)
    numeric = sum(row["numeric_string_equal"] for row in output)
    ldbc = sum(row["ldbc_representation_equal"] for row in output)
    multiset = sum(row["ldbc_row_multiset_equal"] for row in output)
    matched = sum(row["kuzu_present"] and row["neo4j_present"] for row in output)
    print(
        f"rows={len(output)} matched={matched} strict_equal={strict} "
        f"numeric_string_equal={numeric} ldbc_representation_equal={ldbc} "
        f"ldbc_row_multiset_equal={multiset}"
    )
    per_query: dict[str, dict[str, int]] = defaultdict(
        lambda: {"rows": 0, "strict": 0, "ldbc": 0, "multiset": 0}
    )
    for row in output:
        counts = per_query[row["query"]]
        counts["rows"] += 1
        counts["strict"] += int(row["strict_equal"])
        counts["ldbc"] += int(row["ldbc_representation_equal"])
        counts["multiset"] += int(row["ldbc_row_multiset_equal"])
    for query, counts in sorted(per_query.items()):
        print(
            f"{query}: rows={counts['rows']} strict={counts['strict']} "
            f"ldbc_representation={counts['ldbc']} "
            f"ldbc_row_multiset={counts['multiset']}"
        )
    if not args.summary_only:
        for row in output:
            print(
                f"{row['query']}: strict={row['strict_equal']} "
                f"numeric_string={row['numeric_string_equal']} "
                f"ldbc_representation={row['ldbc_representation_equal']} "
                f"ldbc_row_multiset={row['ldbc_row_multiset_equal']} "
                f"kuzu={row['kuzu_seconds']}s neo4j={row['neo4j_seconds']}s"
            )
    return 0 if ldbc == len(output) else 1


if __name__ == "__main__":
    raise SystemExit(main())
