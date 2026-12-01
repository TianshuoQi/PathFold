"""Shared Exp1 query selection metadata for maintenance tools."""

from pathlib import Path
import re

FRAMEWORK_ROOT = Path(__file__).resolve().parents[1]
INC_ROOT = FRAMEWORK_ROOT.parent
INDEX_ROOT = INC_ROOT / "index"
QUERY_MANIFEST = INDEX_ROOT / "exp1_queries.def"


def load_query_catalog() -> dict[str, tuple[str, str, str]]:
    entries = {}
    row_pattern = re.compile(r'INC_QUERY\("([^"]+)", "([^"]+)", "([^"]+)", "([^"]+)"\)')
    for line in QUERY_MANIFEST.read_text().splitlines():
        if not line or line.startswith("//"):
            continue
        match = row_pattern.fullmatch(line)
        if match is None:
            raise ValueError(f"invalid Exp1 query row: {line}")
        workload, paper_query, index, directory = match.groups()
        if index in entries:
            raise ValueError(f"duplicate Exp1 index: {index}")
        entries[index] = (workload, paper_query, directory)
    if len(entries) != 48:
        raise ValueError(f"Exp1 requires 48 queries, found {len(entries)}")
    return entries


QUERY_CATALOG = load_query_catalog()
INDEX_NAMES = tuple(QUERY_CATALOG)
