#!/usr/bin/env python3
"""Convert DBLP .graph query patterns into NeuG Cypher queries.

The input files under dataset/queryset/dblp use a compact graph-pattern format:

  t <vertex-count> <edge-count>
  v <query-vertex-id> <numeric-label> <extra>
  e <src-query-vertex-id> <dst-query-vertex-id> <numeric-edge-label>

The numeric vertex labels used by those files are not part of the GraphDBLP core
schema imported into NeuG in this repository, so the default conversion leaves
query vertices unlabeled. Optional JSON maps can be supplied when a label mapping
is available.
"""

from __future__ import annotations

import os
import argparse
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional, Sequence


DEFAULT_EDGE_TYPES = ("authored", "contains", "contributed_to")


@dataclass(frozen=True)
class QueryVertex:
    vid: int
    label: str
    extra: str


@dataclass(frozen=True)
class QueryEdge:
    src: int
    dst: int
    label: str


@dataclass(frozen=True)
class GraphQuery:
    vertex_count: int
    edge_count: int
    vertices: list[QueryVertex]
    edges: list[QueryEdge]


def load_json_map(path: Optional[Path]) -> dict[str, str]:
    if path is None:
        return {}
    with path.open(encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError(f"mapping file must contain a JSON object: {path}")
    return {str(key): str(value) for key, value in data.items()}


def parse_graph(path: Path) -> GraphQuery:
    vertex_count: Optional[int] = None
    edge_count: Optional[int] = None
    vertices: list[QueryVertex] = []
    edges: list[QueryEdge] = []

    with path.open(encoding="utf-8") as fh:
        for line_no, raw_line in enumerate(fh, 1):
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split()
            tag = parts[0]
            if tag == "t":
                if len(parts) != 3:
                    raise ValueError(f"{path}:{line_no}: expected 't <v> <e>'")
                vertex_count = int(parts[1])
                edge_count = int(parts[2])
            elif tag == "v":
                if len(parts) < 3:
                    raise ValueError(
                        f"{path}:{line_no}: expected 'v <id> <label> [extra]'"
                    )
                vertices.append(
                    QueryVertex(
                        vid=int(parts[1]),
                        label=parts[2],
                        extra=parts[3] if len(parts) > 3 else "",
                    )
                )
            elif tag == "e":
                if len(parts) != 4:
                    raise ValueError(f"{path}:{line_no}: expected 'e <src> <dst> <label>'")
                edges.append(QueryEdge(src=int(parts[1]), dst=int(parts[2]), label=parts[3]))
            else:
                raise ValueError(f"{path}:{line_no}: unsupported line type: {tag}")

    if vertex_count is None or edge_count is None:
        raise ValueError(f"{path}: missing t header")
    if vertex_count != len(vertices):
        raise ValueError(
            f"{path}: header says {vertex_count} vertices but found {len(vertices)}"
        )
    if edge_count != len(edges):
        raise ValueError(f"{path}: header says {edge_count} edges but found {len(edges)}")
    seen = {vertex.vid for vertex in vertices}
    missing = [
        edge
        for edge in edges
        if edge.src not in seen or edge.dst not in seen
    ]
    if missing:
        raise ValueError(f"{path}: found edges referencing missing vertices")
    return GraphQuery(vertex_count, edge_count, vertices, edges)


def format_node(vertex: QueryVertex, vertex_label_map: dict[str, str]) -> str:
    mapped_label = vertex_label_map.get(vertex.label)
    if mapped_label:
        return f"(n{vertex.vid}:{mapped_label})"
    return f"(n{vertex.vid})"


def format_edge_types(edge: QueryEdge, edge_label_map: dict[str, str], default_edge_types: Sequence[str]) -> str:
    mapped = edge_label_map.get(edge.label)
    labels = [mapped] if mapped else list(default_edge_types)
    return "|:".join(labels)


def pairwise_not_equal(names: Sequence[str]) -> list[str]:
    return [
        f"id({left}) <> id({right})"
        for i, left in enumerate(names)
        for right in names[i + 1 :]
    ]


def to_cypher(
    query: GraphQuery,
    source_name: str,
    vertex_label_map: dict[str, str],
    edge_label_map: dict[str, str],
    default_edge_types: Sequence[str],
    directed: bool,
    distinct_nodes: bool,
    distinct_relationships: bool,
) -> str:
    node_patterns = {
        vertex.vid: format_node(vertex, vertex_label_map) for vertex in query.vertices
    }

    rel_patterns: list[str] = []
    for idx, edge in enumerate(query.edges):
        rel_types = format_edge_types(edge, edge_label_map, default_edge_types)
        right = "->" if directed else "-"
        rel_patterns.append(
            f"{node_patterns[edge.src]}-[r{idx}:{rel_types}]{right}{node_patterns[edge.dst]}"
        )

    if not rel_patterns:
        rel_patterns = [node_patterns[vertex.vid] for vertex in query.vertices]

    predicates: list[str] = []
    if distinct_nodes:
        predicates.extend(pairwise_not_equal([f"n{vertex.vid}" for vertex in query.vertices]))
    if distinct_relationships:
        predicates.extend(pairwise_not_equal([f"r{i}" for i in range(len(query.edges))]))

    lines = [
        f"// source: {source_name}",
        f"// vertices: {query.vertex_count}, edges: {query.edge_count}",
        "MATCH " + ",\n      ".join(rel_patterns),
    ]
    if predicates:
        lines.append("WHERE " + "\n  AND ".join(predicates))
    lines.append("RETURN count(*) AS count;")
    return "\n".join(lines) + "\n"


def iter_graph_files(input_dir: Path) -> Iterable[Path]:
    yield from sorted(input_dir.glob("*.graph"))


def write_benchmark_files(args: argparse.Namespace, outputs: Sequence[Path]) -> None:
    args.benchmark_param_output.parent.mkdir(parents=True, exist_ok=True)
    args.benchmark_param_output.write_text("_dummy\n0\n", encoding="utf-8")

    args.benchmark_config.parent.mkdir(parents=True, exist_ok=True)
    rows = [
        "# name|query_path|parameter_path|repeat",
        "# Paths follow the existing NeuG benchmark convention: run from build_debug/.",
    ]
    for output in outputs:
        rows.append(
            "|".join(
                [
                    output.stem,
                    f"{args.benchmark_query_path_prefix}/{output.name}",
                    args.benchmark_param_path,
                    str(args.benchmark_repeat),
                ]
            )
        )
    args.benchmark_config.write_text("\n".join(rows) + "\n", encoding="utf-8")


def convert_all(args: argparse.Namespace) -> int:
    vertex_label_map = load_json_map(args.vertex_label_map)
    edge_label_map = load_json_map(args.edge_label_map)
    default_edge_types = tuple(args.default_edge_types.split(","))
    if any(not item for item in default_edge_types):
        raise ValueError("--default-edge-types cannot contain empty labels")

    args.output_dir.mkdir(parents=True, exist_ok=True)
    manifest_rows = ["source\toutput\tvertices\tedges\tvertex_labels\tedge_labels"]
    outputs: list[Path] = []
    converted = 0
    for src in iter_graph_files(args.input_dir):
        query = parse_graph(src)
        cypher = to_cypher(
            query=query,
            source_name=src.name,
            vertex_label_map=vertex_label_map,
            edge_label_map=edge_label_map,
            default_edge_types=default_edge_types,
            directed=args.directed,
            distinct_nodes=not args.allow_repeated_nodes,
            distinct_relationships=args.distinct_relationships,
        )
        dst = args.output_dir / f"{src.stem}.cypher"
        dst.write_text(cypher, encoding="utf-8")
        outputs.append(dst)
        manifest_rows.append(
            "\t".join(
                [
                    src.name,
                    dst.name,
                    str(query.vertex_count),
                    str(query.edge_count),
                    ",".join(sorted({vertex.label for vertex in query.vertices})),
                    ",".join(sorted({edge.label for edge in query.edges})),
                ]
            )
        )
        converted += 1

    (args.output_dir / "manifest.tsv").write_text(
        "\n".join(manifest_rows) + "\n", encoding="utf-8"
    )
    if not args.skip_benchmark_config:
        write_benchmark_files(args, outputs)
    print(f"converted {converted} graph queries into {args.output_dir}")
    return converted


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Convert DBLP .graph query files into NeuG Cypher."
    )
    parser.add_argument(
        "--input-dir",
        type=Path,
        default=Path(os.environ.get("PATHFOLD_DATA_DIR", "data")) / "queryset/dblp",
        help="Directory containing query_*.graph files.",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("tests/resources/graphdblp/queries/generated"),
        help="Directory to write .cypher files and manifest.tsv.",
    )
    parser.add_argument(
        "--vertex-label-map",
        type=Path,
        help="Optional JSON map from numeric query vertex label to NeuG vertex label.",
    )
    parser.add_argument(
        "--edge-label-map",
        type=Path,
        help="Optional JSON map from numeric query edge label to NeuG edge label.",
    )
    parser.add_argument(
        "--default-edge-types",
        default=",".join(DEFAULT_EDGE_TYPES),
        help="Comma-separated NeuG edge labels used when no edge-label map entry exists.",
    )
    parser.add_argument(
        "--directed",
        action="store_true",
        help="Use directed -> patterns instead of default undirected - patterns.",
    )
    parser.add_argument(
        "--allow-repeated-nodes",
        action="store_true",
        help="Do not add pairwise id(n_i) <> id(n_j) predicates.",
    )
    parser.add_argument(
        "--distinct-relationships",
        action="store_true",
        help="Add pairwise id(r_i) <> id(r_j) predicates. This can be very large.",
    )
    parser.add_argument(
        "--skip-benchmark-config",
        action="store_true",
        help="Do not write the generated NeuG benchmark config and dummy parameter file.",
    )
    parser.add_argument(
        "--benchmark-config",
        type=Path,
        default=Path("tests/resources/graphdblp/configs/graphdblp-generated-queries.cfg"),
        help="Output path for a NeuG benchmark config covering all generated queries.",
    )
    parser.add_argument(
        "--benchmark-query-path-prefix",
        default="../tests/resources/graphdblp/queries/generated",
        help="Query path prefix written into the benchmark config.",
    )
    parser.add_argument(
        "--benchmark-param-path",
        default="../tests/resources/graphdblp/parameters/no_params.txt",
        help="Parameter path written into the benchmark config.",
    )
    parser.add_argument(
        "--benchmark-param-output",
        type=Path,
        default=Path("tests/resources/graphdblp/parameters/no_params.txt"),
        help="Actual output path for the dummy parameter file used by no-parameter queries.",
    )
    parser.add_argument(
        "--benchmark-repeat",
        type=int,
        default=1,
        help="Repeat count written for each generated query in the benchmark config.",
    )
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    convert_all(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
