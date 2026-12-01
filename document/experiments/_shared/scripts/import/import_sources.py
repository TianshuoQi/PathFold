"""Derive source counts and property checks from the actual CSVs, not old runs."""
from __future__ import annotations

import contextlib
import csv
import datetime as dt
import re
import shutil
import subprocess
import tarfile
from pathlib import Path

import yaml

from import_common import configs, digest, fingerprint, save

csv.field_size_limit(1024**3)


def temporal(value, *, milliseconds=False, date_only=False) -> str:
    """Normalize timestamps without floating point or Python-version-dependent fractions."""
    if milliseconds:
        if type(value) is not int:
            raise ValueError("millisecond timestamp must be an integer")
        result = dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc) + dt.timedelta(milliseconds=value)
    elif isinstance(value, dt.datetime):
        result = value
    elif isinstance(value, dt.date):
        result = dt.datetime.combine(value, dt.time())
    else:
        text = str(value).replace("Z", "+00:00")
        match = re.search(r"(?<=\d)\.(\d+)(?=[+-]\d\d:\d\d$|$)", text)
        if match:
            digits = match[1]
            if len(digits) > 6 and any(c != "0" for c in digits[6:]):
                raise ValueError(f"sub-microsecond timestamp cannot be represented exactly: {value}")
            text = text[:match.start()] + "." + digits[:6].ljust(6, "0") + text[match.end():]
        result = dt.datetime.fromisoformat(text)
    if result.tzinfo is None:
        result = result.replace(tzinfo=dt.timezone.utc)
    result = result.astimezone(dt.timezone.utc)
    return result.date().isoformat() if date_only else result.isoformat(timespec="microseconds")


def kind(spec: dict) -> str:
    primitive = spec.get("primitive_type")
    if primitive:
        return {"DT_SIGNED_INT32": "INT32", "DT_SIGNED_INT64": "INT64", "DT_DOUBLE": "DOUBLE", "DT_BOOL": "BOOL"}[primitive]
    if "string" in spec:
        return "STRING"
    return "DATE" if "date" in spec.get("temporal", {}) else "TIMESTAMP"


def normalize(value, logical_type: str, *, engine="source", property_name=""):
    if value is None or value == "":
        return None
    if logical_type in ("INT32", "INT64"):
        if type(value) is int:
            return value
        # orderNum is deliberately STRING in the existing Neo4j import mapping.
        if engine in ("source", "neo4j") and isinstance(value, str) and re.fullmatch(r"[+-]?\d+", value):
            if engine == "neo4j" and property_name != "orderNum":
                raise ValueError(f"unexpected STRING for integer property {property_name}")
            return int(value)
        raise ValueError(f"not an exact integer: {value!r}")
    if logical_type == "DOUBLE":
        return float(value)
    if logical_type == "BOOL":
        if type(value) is bool:
            return value
        if engine == "source" and str(value).lower() in ("true", "false", "0", "1"):
            return str(value).lower() in ("true", "1")
        raise ValueError(f"invalid boolean: {value!r}")
    if logical_type in ("DATE", "TIMESTAMP"):
        return temporal(value, milliseconds=type(value) is int, date_only=logical_type == "DATE")
    if not isinstance(value, str):
        raise ValueError(f"unexpected type for STRING {property_name}: {type(value).__name__}")
    return value


def definitions(workload: str):
    graph_file, mapping_file = configs(workload)
    graph = yaml.safe_load(graph_file.read_text())["schema"]
    mapping = yaml.safe_load(mapping_file.read_text())
    return graph, mapping


def required_files(workload: str) -> set[str]:
    _, mapping = definitions(workload)
    return {name for section in ("vertex_mappings", "edge_mappings") for item in mapping[section] for name in item["inputs"]}


@contextlib.contextmanager
def archive_stream(path: Path):
    if path.name.endswith(".zst"):
        process = subprocess.Popen(["zstd", "-dc", str(path)], stdout=subprocess.PIPE)
        try:
            with tarfile.open(fileobj=process.stdout, mode="r|") as archive:
                yield archive
            if process.wait() != 0:
                raise RuntimeError(f"zstd failed: {path}")
        finally:
            if process.stdout:
                process.stdout.close()
            if process.poll() is None:
                process.terminate()
                process.wait()
    else:
        with tarfile.open(path, mode="r:*") as archive:
            yield archive


def extract_snapshot(archive: Path, destination: Path, workload: str) -> None:
    """Copy only mapped regular CSVs; never trust archive paths or links."""
    wanted = required_files(workload)
    if any(Path(name).name != name for name in wanted):
        raise ValueError("This source format requires flat CSV mappings")
    destination.mkdir(parents=True, exist_ok=False)
    found = set()
    with archive_stream(archive) as members:
        for member in members:
            name = Path(member.name)
            if name.name not in wanted:
                continue
            if workload == "finbench" and name.parent.name != "snapshot":
                continue
            if name.is_absolute() or ".." in name.parts:
                raise ValueError(f"unsafe archive member path: {member.name}")
            if not member.isfile() or member.issym() or member.islnk():
                raise ValueError(f"mapped CSV is not a regular archive member: {member.name}")
            if name.name in found:
                raise ValueError(f"duplicate mapped CSV: {name.name}")
            with members.extractfile(member) as source, (destination / name.name).open("wb") as target:
                shutil.copyfileobj(source, target, 8 * 1024**2)
            found.add(name.name)
    if found != wanted:
        raise ValueError(f"missing mapped CSVs: {sorted(wanted - found)}")


def column_index(header: list[str], spec: dict, path: Path) -> int:
    index = spec["column"]["index"]
    if index >= len(header) or header[index] != spec["column"]["name"]:
        raise ValueError(f"{path}: column mapping mismatch: {spec['column']}, header={header}")
    return index


def build_inventory(source: Path, workload: str, samples_per_table: int) -> dict:
    graph, mapping = definitions(workload)
    nodes = {item["type_name"]: item for item in graph["vertex_types"]}
    edges = {item["type_name"]: item for item in graph["edge_types"]}
    result = {"workload": workload, "source": str(source), "files": [], "tables": [], "samples": [], "schema": graph}
    for section, vertex in (("vertex_mappings", True), ("edge_mappings", False)):
        for entry in mapping[section]:
            name = entry["type_name"] if vertex else entry["type_triplet"]["edge"]
            definition = (nodes if vertex else edges)[name]
            types = {p["property_name"]: kind(p["property_type"]) for p in definition.get("properties", [])}
            total = 0
            selected = 0
            for relative in entry["inputs"]:
                path = source / relative
                before = path.stat()
                sha = digest(path)
                with path.open(newline="") as stream:
                    reader = csv.reader(stream, delimiter="|", quoting=csv.QUOTE_NONE)
                    header = next(reader)
                    properties = [(p["property"], column_index(header, p, path)) for p in entry.get("column_mappings", [])]
                    if vertex:
                        key = definition["primary_keys"]
                        if len(key) != 1:
                            raise ValueError("only one-column primary keys are supported")
                    else:
                        triplet = entry["type_triplet"]
                        source_columns = entry["source_vertex_mappings"]
                        target_columns = entry["destination_vertex_mappings"]
                        if len(source_columns) != 1 or len(target_columns) != 1:
                            raise ValueError("only one-column endpoints are supported")
                        start = column_index(header, source_columns[0], path)
                        end = column_index(header, target_columns[0], path)
                    rows = 0
                    for row in reader:
                        if len(row) != len(header):
                            raise ValueError(f"{path}: row {rows + 2} has {len(row)} columns, expected {len(header)}")
                        rows += 1
                        if selected >= samples_per_table:
                            continue
                        values = [normalize(row[index], types[prop]) for prop, index in properties]
                        sample = {"table": name, "kind": "vertex" if vertex else "edge", "properties": [p for p, _ in properties], "types": [types[p] for p, _ in properties], "expected": values}
                        if vertex:
                            key_index = sample["properties"].index(key[0])
                            sample.update(key=key[0], id=values[key_index])
                        else:
                            sample.update(source=triplet["source_vertex"], target=triplet["destination_vertex"], source_id=int(row[start]), target_id=int(row[end]))
                        result["samples"].append(sample)
                        selected += 1
                after = path.stat()
                if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                    raise RuntimeError(f"source changed while reading: {path}")
                result["files"].append({"name": relative, "sha256": sha, "bytes": after.st_size, "mtime_ns": after.st_mtime_ns, "header": header, "rows": rows})
                total += rows
            table = {"name": name, "kind": "vertex" if vertex else "edge", "rows": total}
            if not vertex:
                table.update(source=entry["type_triplet"]["source_vertex"], target=entry["type_triplet"]["destination_vertex"])
            result["tables"].append(table)
    result["nodes"] = sum(t["rows"] for t in result["tables"] if t["kind"] == "vertex")
    result["edges"] = sum(t["rows"] for t in result["tables"] if t["kind"] == "edge")
    result["fingerprint"] = fingerprint({"files": [{k: v for k, v in f.items() if k != "mtime_ns"} for f in result["files"]], "schema": graph, "mapping": mapping})
    return result
