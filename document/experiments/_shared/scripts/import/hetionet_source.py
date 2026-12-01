"""Hetionet v1.0 input validation and source-derived inventory, shared by loaders."""
from __future__ import annotations

import csv
import gzip
import hashlib
import io
import re
import shutil
import subprocess
from contextlib import contextmanager
from pathlib import Path

from import_common import digest, fingerprint

EDGE_GIT_BLOB = "81f59db48939d980265de7ecb79f33c0bdd1330b"
EDGE_FILE = "hetnet/tsv/hetionet-v1.0-edges.sif.gz"
NODE_FILE = "hetnet/tsv/hetionet-v1.0-nodes.tsv"
REQUIRED_FILES = (
    NODE_FILE, EDGE_FILE, "hetnet/neo4j/labels.tsv", "hetnet/neo4j/types.tsv",
    "describe/edges/metaedges.tsv", "describe/nodes/metanodes.tsv",
)


def tsv(path):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        yield from csv.DictReader(stream, delimiter="\t")


def load_metadata(source: Path, *, strict=True):
    labels = {}
    for row in tsv(source / "hetnet/neo4j/labels.tsv"):
        if row["metanode"] in labels or row["label"] in labels.values():
            raise ValueError("duplicate Hetionet node mapping")
        labels[row["metanode"]] = row["label"]
    types = {}
    for row in tsv(source / "hetnet/neo4j/types.tsv"):
        if row["metaedge"] in types or row["rel_type"] in types.values():
            raise ValueError("duplicate Hetionet relationship mapping")
        types[row["metaedge"]] = row["rel_type"]
    relationships = {}
    for row in tsv(source / "describe/edges/metaedges.tsv"):
        separator = " > " if " > " in row["metaedge"] else " - "
        start, _, end = row["metaedge"].split(separator, 2)
        if row["abbreviation"] in relationships:
            raise ValueError("duplicate Hetionet metaedge abbreviation")
        relationships[row["abbreviation"]] = (types[row["metaedge"]], labels[start], labels[end])
    if set(types.values()) != {r[0] for r in relationships.values()}:
        raise ValueError("Hetionet relationship metadata sets differ")
    if any(not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", name) for name in [*labels.values(), *types.values()]):
        raise ValueError("invalid Hetionet schema identifier")
    if strict and (len(labels), len(relationships)) != (11, 24):
        raise ValueError("Hetionet v1.0 requires 11 node types and 24 relationship types")
    return labels, relationships


def edge_bytes(source: Path):
    """Resolve a real gzip or a verified local LFS object; never replace corrupt input."""
    path = source / EDGE_FILE
    raw = path.read_bytes()
    if raw.startswith(b"\x1f\x8b"):
        return raw, {"method": "gzip", "sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw)}
    try:
        pointer = raw.decode("ascii")
    except UnicodeDecodeError as error:
        raise ValueError("Hetionet edges are neither gzip data nor a Git LFS pointer") from error
    oid = re.search(r"^oid sha256:([a-f0-9]{64})$", pointer, re.M)
    size = re.search(r"^size (\d+)$", pointer, re.M)
    if not pointer.startswith("version https://git-lfs.github.com/spec/v1\n") or not oid or not size:
        raise ValueError("Hetionet edges are neither gzip data nor a valid Git LFS pointer")
    git_dir = subprocess.run(["git", "-C", str(source), "rev-parse", "--git-common-dir"], text=True, capture_output=True, check=True).stdout.strip()
    cache = (source / git_dir).resolve() / "lfs/objects" / oid[1][:2] / oid[1][2:4] / oid[1]
    if cache.is_file():
        data, method = cache.read_bytes(), "local-lfs-object"
    else:
        result = subprocess.run(["git", "-C", str(source), "cat-file", "blob", EDGE_GIT_BLOB], capture_output=True)
        if result.returncode:
            raise FileNotFoundError("Hetionet LFS edge data is unavailable locally; fetch the LFS object before importing")
        data, method = result.stdout, "verified-v1.0-git-blob"
    if len(data) != int(size[1]) or hashlib.sha256(data).hexdigest() != oid[1] or not data.startswith(b"\x1f\x8b"):
        raise ValueError("recovered Hetionet edge data does not match the LFS SHA256/size")
    return data, {"method": method, "sha256": oid[1], "bytes": len(data)}


@contextmanager
def edge_text_stream(source: Path):
    data, _ = edge_bytes(source)
    with gzip.GzipFile(fileobj=io.BytesIO(data)) as compressed:
        with io.TextIOWrapper(compressed, encoding="utf-8-sig", newline="") as text:
            yield text


def source_signature(source: Path):
    for name in REQUIRED_FILES:
        if not (source / name).is_file():
            raise FileNotFoundError(source / name)
    load_metadata(source)
    data, provenance = edge_bytes(source)
    hashes = {name: digest(source / name) for name in REQUIRED_FILES if name != EDGE_FILE}
    hashes[EDGE_FILE] = provenance["sha256"]
    return hashes, provenance, data


def freeze_source(source: Path, target: Path, hashes: dict, edges: bytes):
    target.mkdir(parents=True, exist_ok=False)
    for name in REQUIRED_FILES:
        dest = target / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        if name == EDGE_FILE:
            dest.write_bytes(edges)
        else:
            shutil.copy2(source / name, dest)
        if digest(dest) != hashes[name]:
            raise RuntimeError(f"Hetionet source changed while freezing: {name}")


def build_inventory(source: Path, samples_per_table: int, *, strict=True):
    labels, relationships = load_metadata(source, strict=strict)
    declared_nodes = {labels[r["metanode"]]: int(r["nodes"]) for r in tsv(source / "describe/nodes/metanodes.tsv")}
    declared_edges = {relationships[r["abbreviation"]][0]: int(r["edges"]) for r in tsv(source / "describe/edges/metaedges.tsv")}
    node_counts = {label: 0 for label in labels.values()}
    edge_counts = {spec[0]: 0 for spec in relationships.values()}
    node_ids, samples, chosen, longest, special = {}, [], set(), {}, {}

    def node_sample(row, label):
        return {"kind": "vertex", "table": label, "key": "id", "id": row["id"],
                "properties": ["id", "identifier", "name", "kind"], "types": ["STRING"] * 4,
                "expected": [row["id"], row["id"].split("::", 1)[1], row["name"], row["kind"]]}

    for row in tsv(source / NODE_FILE):
        full_id = row["id"]
        if full_id in node_ids or "::" not in full_id or full_id.split("::", 1)[0] != row["kind"]:
            raise ValueError(f"duplicate or malformed Hetionet node ID: {full_id}")
        label = labels[row["kind"]]
        node_ids[full_id] = label
        sample = node_sample(row, label)
        if node_counts[label] < samples_per_table:
            samples.append(sample)
            chosen.add(full_id)
        if label not in longest or len(row["name"].encode()) > longest[label][0]:
            longest[label] = (len(row["name"].encode()), sample)
        if label not in special and any(c in row["name"] for c in ['|', '"', "'", '\\', '\n', '\t']):
            special[label] = sample
        node_counts[label] += 1
    for sample in [*[v[1] for v in longest.values()], *special.values()]:
        if sample["id"] not in chosen:
            samples.append(sample)
            chosen.add(sample["id"])
    with edge_text_stream(source) as stream:
        for row in csv.DictReader(stream, delimiter="\t"):
            rel, start, end = relationships[row["metaedge"]]
            if node_ids.get(row["source"]) != start or node_ids.get(row["target"]) != end:
                raise ValueError(f"missing or wrongly typed Hetionet edge endpoint: {row}")
            if edge_counts[rel] < samples_per_table:
                samples.append({"kind": "edge", "table": rel, "source": start, "target": end,
                                "source_id": row["source"], "target_id": row["target"],
                                "properties": ["metaedge"], "types": ["STRING"], "expected": [row["metaedge"]]})
            edge_counts[rel] += 1
    if node_counts != declared_nodes or edge_counts != declared_edges:
        raise ValueError("Hetionet per-type source counts differ from the declared metadata")
    if strict and (sum(node_counts.values()), sum(edge_counts.values())) != (47031, 2250197):
        raise ValueError("Hetionet v1.0 total counts differ")
    properties = lambda names: [{"property_name": p, "property_type": {"string": {"long_text": None}}} for p in names]
    schema = {"vertex_types": [{"type_name": label, "properties": properties(["id", "identifier", "name", "kind"]), "primary_keys": ["id"]} for label in labels.values()],
              "edge_types": [{"type_name": rel, "properties": properties(["metaedge"]), "vertex_type_pair_relations": [{"source_vertex": start, "destination_vertex": end}]} for rel, start, end in relationships.values()]}
    files = [{"name": name, "sha256": digest(source / name), "bytes": (source / name).stat().st_size, "mtime_ns": (source / name).stat().st_mtime_ns} for name in REQUIRED_FILES]
    tables = [{"kind": "vertex", "name": label, "rows": count} for label, count in node_counts.items()]
    tables += [{"kind": "edge", "name": rel, "source": start, "target": end, "rows": edge_counts[rel]} for rel, start, end in relationships.values()]
    result = {"workload": "hetionet", "version": "1.0", "source": str(source), "schema": schema, "tables": tables, "samples": samples, "files": files,
              "nodes": sum(node_counts.values()), "edges": sum(edge_counts.values()), "source_checks": ["unique node IDs", "all edge endpoints and types", "all per-type metadata counts", "gzip CRC", "longest and quoted node-name samples"]}
    result["fingerprint"] = fingerprint({"schema": schema, "files": [{k: v for k, v in f.items() if k != "mtime_ns"} for f in files]})
    return result
