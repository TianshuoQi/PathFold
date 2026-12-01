#!/usr/bin/env python3
"""Generate NeuG Hetionet local-prefix FILL files from baselines.

Each query gets one proper prefix: one hop for two-hop queries and 3-04,
and two hops for the remaining three- or four-hop queries. A second aggregate FILL
after the prefix is intentionally avoided because aggregate weights cannot be
composed correctly; Rewriter V3 now stops after the first aggregate rewrite.
"""

from __future__ import annotations

import argparse
import re
from pathlib import Path


NEUG_ROOT = Path(__file__).resolve().parents[2]
BASELINE_ROOT = NEUG_ROOT / "queries" / "baseline" / "hetionet"
INDEX_ROOT = NEUG_ROOT / "queries" / "index" / "hetionet"
OPTIMIZED_ROOT = NEUG_ROOT / "queries" / "optimized" / "hetionet"
BASELINE_ONLY_PATH = INDEX_ROOT / "baseline-only.txt"
SPECIALIZED_OPTIMIZED_QUERIES = {
    "3-07-CiPCiCtD",
    "3-12-CtDdGuD",
    "4-02-CbGpBPpGaD",
    "4-03-CbGpPWpGaD",
}
# Symmetric prefixes can have multiple structural matches. Bind the suffix
# anchor first so the automatic FILL matcher chooses the retained endpoint.
SUFFIX_FIRST_QUERIES = {
    "3-01-CbGbCtD",
    "3-04-CcSEcCtD",
    "3-05-CdGdCtD",
    "3-08-CpDpCtD",
    "3-09-CrCrCtD",
    "3-18-CuGuCtD",
}
EDGE_PATTERN = re.compile(
    r"^\s*MATCH\s+\(([A-Za-z]\w*)(?::([A-Za-z]\w*))?\)"
    r"-\[:([A-Za-z]\w*)\]-"
    r"\(([A-Za-z]\w*)(?::([A-Za-z]\w*))?\)\s*$"
)


def property_component(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", value.lower()).strip("_")


def baseline_only_queries() -> set[str]:
    if not BASELINE_ONLY_PATH.exists():
        return set()
    queries: set[str] = set()
    for line in BASELINE_ONLY_PATH.read_text(encoding="utf-8").splitlines():
        value = line.split("#", 1)[0].strip()
        if value:
            queries.add(value)
    return queries


def match_chain(chain: list[tuple[str, str, str]]) -> str:
    if len(chain) < 2:
        raise ValueError("FILL chain must contain at least one relationship")
    text = f"({chain[0][0]}:{chain[0][1]})"
    for (_left, _left_label, relationship), (right, right_label, _next_rel) in zip(
        chain, chain[1:]
    ):
        text += f"-[:{relationship}]-({right}:{right_label})"
    return text


def fill_statement(
    chain: list[tuple[str, str, str]],
    target_variable: str,
    target_label: str,
    property_name: str,
) -> str:
    return (
        f"FILL {target_label}({property_name}) FROM (\n"
        f"  MATCH {match_chain(chain)}"
        + f"\n  RETURN {target_variable}.id, count(*) AS {property_name}\n);"
    )


def parse_chain(match_body: str, path: Path) -> list[tuple[str, str, str]]:
    labels: dict[str, str] = {}
    edges: list[tuple[str, str, str]] = []
    for line in match_body.splitlines():
        match = EDGE_PATTERN.fullmatch(line)
        if match is None:
            raise ValueError(f"unsupported Hetionet MATCH clause in {path}: {line}")
        left, left_label, relationship, right, right_label = match.groups()
        if left_label:
            labels[left] = left_label
        if right_label:
            labels[right] = right_label
        edges.append((left, relationship, right))
    if not edges:
        raise ValueError(f"query has no relationships: {path}")
    for previous, current in zip(edges, edges[1:]):
        if previous[2] != current[0]:
            raise ValueError(f"query is not a linear chain: {path}")
    variables = [edges[0][0], *(edge[2] for edge in edges)]
    try:
        return [
            (variable, labels[variable], edges[index][1] if index < len(edges) else "")
            for index, variable in enumerate(variables)
        ]
    except KeyError as exc:
        raise ValueError(f"missing node label in {path}: {exc}") from exc


def local_materializations(
    chain: list[tuple[str, str, str]],
    query_name: str = "",
) -> list[tuple[str, str, str]]:
    relationship_count = len(chain) - 1
    if relationship_count == 2 or query_name == "3-04-CcSEcCtD":
        prefix = chain[:2]
    else:
        prefix = chain[:3]
    prefix_source = prefix[0][1]
    prefix_relationships = "_".join(item[2] for item in prefix[:-1])
    prefix_property = (
        f"het_{property_component(prefix_relationships)}_from_"
        f"{property_component(prefix_source)}_count"
    )
    return [
        (
            prefix[-1][1],
            prefix_property,
            fill_statement(prefix, prefix[-1][0], prefix[-1][1], prefix_property),
        )
    ]


def generated_files(path: Path) -> tuple[Path, str, Path, str]:
    query = path.read_text(encoding="utf-8").strip()
    match_body, separator, return_clause = query.rpartition("\nRETURN ")
    if not separator or return_clause.strip() != "count(*) AS count":
        raise ValueError(f"unsupported Hetionet query shape: {path}")

    chain = parse_chain(match_body, path)
    materializations = local_materializations(chain, path.stem)
    properties = list(dict.fromkeys((label, prop) for label, prop, _fill in materializations))
    setup_lines = [
        f"ALTER TABLE {label} ADD IF NOT EXISTS {prop} INT64 DEFAULT 0;"
        for label, prop in properties
    ]
    setup_lines.extend(fill for _label, _prop, fill in materializations)
    setup = "\n".join(setup_lines) + "\n"
    optimized = query + "\n"
    if path.stem in SUFFIX_FIRST_QUERIES:
        clauses = [
            f"MATCH ({left}:{left_label})-[:{relationship}]-({right}:{right_label})"
            for (left, left_label, relationship), (right, right_label, _) in zip(
                chain, chain[1:]
            )
        ]
        optimized = "\n".join(reversed(clauses)) + "\nRETURN count(*) AS count\n"
    return (
        INDEX_ROOT / path.stem / "index.cypher",
        setup,
        OPTIMIZED_ROOT / f"{path.stem}.cypher",
        optimized,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="fail when generated files differ")
    args = parser.parse_args()

    changed: list[Path] = []
    baseline_only = baseline_only_queries()
    baseline_names = {path.stem for path in BASELINE_ROOT.glob("*.cypher")}
    unknown = sorted(baseline_only - baseline_names)
    if unknown:
        raise SystemExit(
            "baseline-only Hetionet queries do not exist: " + ", ".join(unknown)
        )

    for baseline in sorted(BASELINE_ROOT.glob("*.cypher")):
        outputs = generated_files(baseline)
        generated = []
        if baseline.stem in baseline_only:
            stale_index = outputs[0]
            if stale_index.exists():
                changed.append(stale_index)
                if not args.check:
                    stale_index.unlink()
        else:
            generated.append((outputs[0], outputs[1]))
        if baseline.stem not in SPECIALIZED_OPTIMIZED_QUERIES:
            generated.append((outputs[2], outputs[3]))
        for path, content in generated:
            if path.exists() and path.read_text(encoding="utf-8") == content:
                continue
            changed.append(path)
            if not args.check:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content, encoding="utf-8")

    if changed:
        print("generated files differ:")
        for path in changed:
            print(path.relative_to(NEUG_ROOT))
        return 1 if args.check else 0
    print("NeuG Hetionet generated files are up to date")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
