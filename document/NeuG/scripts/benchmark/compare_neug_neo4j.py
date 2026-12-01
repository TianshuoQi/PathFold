#!/usr/bin/env python3
"""Compare NeuG IC or LSQB detail CSV results with Neo4j baseline details."""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import sys
from pathlib import Path
from typing import Any


IC_QUERY_NAMES = {
    "ic1": "interactive-complex-1",
    "ic3": "interactive-complex-3",
    "ic5": "interactive-complex-5",
    "ic12": "interactive-complex-12",
    "ic14": "interactive-complex-14",
}


ResultKey = tuple[str, int]


def load_results(path: Path, delimiter: str, result_column: str) -> dict[ResultKey, list[Any]]:
    results: dict[ResultKey, list[Any]] = {}
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle, delimiter=delimiter):
            if row.get("phase") != "performance" or row.get("status", "OK") != "OK":
                continue
            parameter_index = int(row.get("parameter_index") or row.get("param_index") or 1)
            key = (row["query"], parameter_index)
            payload = json.loads(row[result_column])
            previous = results.get(key)
            if previous is not None and previous != payload:
                raise ValueError(f"inconsistent repeated result for {key} in {path}")
            results[key] = payload
    return results


def epoch_millis(value: str) -> int:
    parsed = dt.datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return int(parsed.timestamp() * 1000)


def triples(value: list[list[Any]]) -> list[tuple[Any, ...]]:
    return sorted(tuple(item) for item in value if any(field is not None for field in item))


def normalize_neug_ic(query: str, rows: list[Any]) -> list[Any]:
    if query == "ic1":
        return [
            {
                "friendId": row[0],
                "distanceFromPerson": row[1],
                "friendLastName": row[2],
                "friendBirthday": epoch_millis(row[3]),
                "friendCreationDate": epoch_millis(row[4]),
                "friendGender": row[5],
                "friendBrowserUsed": row[6],
                "friendLocationIp": row[7],
                "friendCityName": row[8],
                "friendEmails": sorted(row[9].split(";")) if row[9] else [],
                "friendLanguages": sorted(row[10].split(";")) if row[10] else [],
                "friendUniversities": triples(row[11]),
                "friendCompanies": triples(row[12]),
            }
            for row in rows
        ]
    if query == "ic5":
        return [{"forumName": row[0], "postCount": row[1]} for row in rows]
    if query == "ic12":
        return [
            {
                "personId": row[0],
                "personFirstName": row[1],
                "personLastName": row[2],
                "tagNames": sorted(row[3]),
                "replyCount": row[4],
            }
            for row in rows
        ]
    if query == "ic14":
        return [{"personIdsInPath": row[0], "pathWeight": row[1]} for row in rows]
    return rows


def normalize_neo4j_ic(query: str, rows: list[Any]) -> list[Any]:
    if query == "ic1":
        for row in rows:
            row["friendEmails"] = sorted(row["friendEmails"])
            row["friendLanguages"] = sorted(row["friendLanguages"])
            row["friendUniversities"] = triples(row["friendUniversities"])
            row["friendCompanies"] = triples(row["friendCompanies"])
    elif query == "ic12":
        for row in rows:
            row["tagNames"] = sorted(row["tagNames"])
    return rows


def compare_ic(
    neug: dict[ResultKey, list[Any]], neo4j: dict[ResultKey, list[Any]]
) -> list[tuple[str, int, bool, int, int]]:
    compared = []
    for query, neo4j_query in IC_QUERY_NAMES.items():
        parameter_indexes = sorted(
            index
            for candidate, index in neug
            if candidate == query and (neo4j_query, index) in neo4j
        )
        for parameter_index in parameter_indexes:
            left = normalize_neug_ic(query, neug[(query, parameter_index)])
            right = normalize_neo4j_ic(
                query, neo4j[(neo4j_query, parameter_index)]
            )
            if query == "ic14":
                left = sorted(left, key=lambda item: json.dumps(item, sort_keys=True))
                right = sorted(right, key=lambda item: json.dumps(item, sort_keys=True))
            compared.append(
                (query, parameter_index, left == right, len(left), len(right))
            )
    return compared


def scalar(rows: list[Any]) -> Any:
    if len(rows) != 1:
        return rows
    row = rows[0]
    if isinstance(row, list) and len(row) == 1:
        return row[0]
    if isinstance(row, dict) and len(row) == 1:
        return next(iter(row.values()))
    return row


def compare_lsqb(
    neug: dict[ResultKey, list[Any]], neo4j: dict[ResultKey, list[Any]]
) -> list[tuple[str, int, bool, int, int]]:
    compared = []
    for query, parameter_index in sorted(
        set(neug) & set(neo4j), key=lambda value: (int(value[0][1:]), value[1])
    ):
        left = scalar(neug[(query, parameter_index)])
        right = scalar(neo4j[(query, parameter_index)])
        compared.append(
            (
                query,
                parameter_index,
                left == right,
                len(neug[(query, parameter_index)]),
                len(neo4j[(query, parameter_index)]),
            )
        )
    return compared


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workload", choices=["ic", "lsqb"], required=True)
    parser.add_argument("--neug", type=Path, required=True)
    parser.add_argument("--neo4j", type=Path, required=True)
    args = parser.parse_args()

    neug = load_results(args.neug, ",", "results")
    neo4j = load_results(args.neo4j, "|", "result_preview")
    compared = compare_ic(neug, neo4j) if args.workload == "ic" else compare_lsqb(neug, neo4j)
    if not compared:
        raise ValueError("no common successful performance query results found")

    writer = csv.writer(sys.stdout)
    writer.writerow(["query", "parameter_index", "equal", "neug_rows", "neo4j_rows"])
    for query, parameter_index, equal, neug_rows, neo4j_rows in compared:
        writer.writerow(
            [query, parameter_index, str(equal).lower(), neug_rows, neo4j_rows]
        )
    return 0 if all(item[2] for item in compared) else 1


if __name__ == "__main__":
    raise SystemExit(main())
