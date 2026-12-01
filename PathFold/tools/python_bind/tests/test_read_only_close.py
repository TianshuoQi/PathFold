#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""A read-only open must leave the database directory untouched (audit A18).

Python opens default to checkpoint_on_close=True. Before the fix, closing a
mode="r" database still compacted and dumped the graph, rewrote graph.yaml
and the catalog shadow files, so experiment runs that opened a shared DB
"read-only" rewrote it.
"""

import hashlib
import os
import sys

sys.path.append(os.path.join(os.path.dirname(__file__), "../"))
from neug.database import Database  # noqa: E402


def _snapshot(root):
    files = {}
    for dirpath, _, names in os.walk(root):
        for name in names:
            path = os.path.join(dirpath, name)
            with open(path, "rb") as handle:
                digest = hashlib.sha1(handle.read()).hexdigest()
            files[os.path.relpath(path, root)] = (digest, os.stat(path).st_mtime_ns)
    return files


def _create(path):
    db = Database(db_path=path, mode="w")
    conn = db.connect()
    for query in [
        "CREATE NODE TABLE P(id INT64, PRIMARY KEY(id))",
        "CREATE REL TABLE K(FROM P TO P, w INT64)",
        "CREATE (:P {id: 1}), (:P {id: 2})",
        "MATCH (a:P {id: 1}), (b:P {id: 2}) CREATE (a)-[:K {w: 5}]->(b)",
    ]:
        conn.execute(query)
    conn.close()
    db.close()


def _read(path, mode, **kwargs):
    db = Database(db_path=path, mode=mode, **kwargs)
    conn = db.connect()
    rows = [list(row) for row in conn.execute("MATCH (a:P)-[k:K]->(b:P) RETURN a.id, b.id, k.w")]
    conn.close()
    db.close()
    return rows


def test_read_only_close_does_not_rewrite_files(tmp_path):
    path = str(tmp_path / "db")
    _create(path)
    before = _snapshot(path)
    assert _read(path, "r") == [[1, 2, 5]]
    assert _read(path, "read-only", checkpoint_on_close=True) == [[1, 2, 5]]
    assert _snapshot(path) == before


def test_read_write_close_still_checkpoints(tmp_path):
    path = str(tmp_path / "db")
    _create(path)
    before = _snapshot(path)
    assert _read(path, "w") == [[1, 2, 5]]
    assert _snapshot(path) != before
    assert _read(path, "r") == [[1, 2, 5]]
