"""Regression for exhausted arbitrary-path frontiers, without a hop cap."""

from collections import Counter
from time import perf_counter

import pytest

Database = pytest.importorskip("neug.database").Database


@pytest.fixture
def path_graph(tmp_path, monkeypatch):
    monkeypatch.setenv("NEUG_DISABLE_INDEX_REWRITE", "1")
    db = Database(str(tmp_path / "paths"), mode="w", max_thread_num=1)
    conn = db.connect()
    conn.execute("CREATE NODE TABLE V(id INT64, keep BOOL, PRIMARY KEY(id))")
    conn.execute("CREATE REL TABLE E(FROM V TO V)")
    for i in [*range(41), 100, 101, 102, 999]:
        conn.execute(f"CREATE (:V {{id:{i}, keep:true}})")
    edges = [(i, i + 1) for i in range(40)] + [(100, 101), (100, 102), (101, 102), (102, 100)]
    for a, b in edges:
        conn.execute(f"MATCH (a:V {{id:{a}}}),(b:V {{id:{b}}}) CREATE (a)-[:E]->(b)")
    try:
        yield conn, edges
    finally:
        conn.close()
        db.close()


def run_path(conn, start, direction, bounds, lower_end=0):
    # The end-vertex predicate forces arbitrary path materialization; the
    # endpoint-only fast path already handled an exhausted frontier correctly.
    arrow = {"out": f"-[:E*{bounds}]->", "in": f"<-[:E*{bounds}]-", "both": f"-[:E*{bounds}]-"}[direction]
    return list(conn.execute(
        f"MATCH (a:V {{id:{start}}}){arrow}(b:V) "
        f"WHERE b.keep = true AND b.id >= {lower_end} RETURN b.id ORDER BY b.id"
    ))


@pytest.mark.parametrize("direction,start,expected", [
    ("out", 0, [[i] for i in range(41)]),
    ("in", 40, [[i] for i in range(41)]),
    ("both", 999, [[999]]),
    ("out", -1, []),
])
def test_unbounded_frontier_terminates_and_keeps_long_paths(path_graph, direction, start, expected):
    conn, _ = path_graph
    begun = perf_counter()
    assert run_path(conn, start, direction, "0..") == expected
    # Old code spends about 9 s visiting empty layers on the benchmark host.
    # This intentionally generous bound includes compilation and execution.
    assert perf_counter() - begun < 5.0


@pytest.mark.parametrize("bounds,expected", [
    ("0..0", [[0]]), ("0..1", [[0], [1]]), ("1..1", [[1]]),
    ("32..40", [[i] for i in range(32, 41)]), ("41..45", []),
])
def test_hop_bounds_and_exhaustion_before_lower_bound(path_graph, bounds, expected):
    conn, _ = path_graph
    assert run_path(conn, 0, "out", bounds) == expected


@pytest.mark.parametrize("direction", ["out", "in", "both"])
def test_bounded_cycles_preserve_walk_multiplicity(path_graph, direction):
    conn, edges = path_graph
    frontier = Counter({100: 1})
    expected = Counter()
    for depth in range(5):
        if depth >= 1:
            expected.update(frontier)
        following = Counter()
        for a, b in edges:
            if direction in ("out", "both"):
                following[b] += frontier[a]
            if direction in ("in", "both"):
                following[a] += frontier[b]
        frontier = +following
    assert Counter(row[0] for row in run_path(conn, 100, direction, "1..4", 100)) == expected
