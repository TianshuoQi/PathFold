"""Timestamp edge predicates preserve semantics across edge storage layouts."""

import pytest
from neug import Database

CUTOFF = "2020-01-02 00:00:00"
CUTOFF_MS = 1577923200000


@pytest.fixture
def timestamp_graph(tmp_path):
    db = Database(
        str(tmp_path / "timestamp_predicates"),
        mode="w",
        max_thread_num=1,
        checkpoint_on_close=False,
    )
    conn = db.connect()
    conn.execute("CREATE NODE TABLE SRC(id INT64, PRIMARY KEY(id))")
    conn.execute("CREATE NODE TABLE DST(id INT64, PRIMARY KEY(id))")
    conn.execute("CREATE (:SRC {id: 1}), (:SRC {id: 2})")
    conn.execute("CREATE (:DST {id: 10}), (:DST {id: 20}), (:DST {id: 30})")
    for label, fields in [
        ("ONEPROP", "joinDate TIMESTAMP"),
        ("TWOPROP", "joinDate TIMESTAMP, score INT64"),
        ("DATESECOND", "score INT64, joinDate TIMESTAMP"),
    ]:
        conn.execute(f"CREATE REL TABLE {label}(FROM SRC TO DST, {fields})")
        for day, dst in [(1, 10), (2, 20), (3, 30)]:
            props = f"joinDate: TIMESTAMP('2020-01-0{day} 00:00:00')"
            if label != "ONEPROP":
                props += f", score: {100 + dst}"
            conn.execute(
                f"MATCH (s:SRC), (d:DST) WHERE s.id = 1 AND d.id = {dst} "
                f"CREATE (s)-[:{label} {{{props}}}]->(d)"
            )
    try:
        yield conn
    finally:
        conn.close()
        db.close()


@pytest.mark.parametrize("label", ["ONEPROP", "TWOPROP", "DATESECOND"])
@pytest.mark.parametrize(
    "operator,ids",
    [
        (">", [30]),
        (">=", [20, 30]),
        ("<", [10]),
        ("<=", [10, 20]),
        ("=", [20]),
        ("<>", [10, 30]),
    ],
)
def test_literal_and_parameter_edge_comparisons(timestamp_graph, label, operator, ids):
    conn = timestamp_graph
    for rhs, params in [
        (f"TIMESTAMP('{CUTOFF}')", {}),
        ("$cutoff", {"cutoff": CUTOFF_MS}),
    ]:
        query = (
            f"MATCH (s:SRC)-[e:{label}]->(d:DST) WHERE s.id = 1 "
            f"AND e.joinDate {operator} {rhs} RETURN d.id, e.joinDate ORDER BY d.id"
        )
        rows = list(conn.execute(query, access_mode="r", parameters=params))
        assert [row[0] for row in rows] == ids
        assert [row[1].day for row in rows] == [i // 10 for i in ids]


@pytest.mark.parametrize(
    "pattern",
    [
        "(s:SRC)-[e:DATESECOND]->(d:DST)",
        "(d:DST)<-[e:DATESECOND]-(s:SRC)",
        "(s:SRC)-[e:DATESECOND]-(d:DST)",
    ],
)
def test_timestamp_second_property_and_directions(timestamp_graph, pattern):
    rows = list(
        timestamp_graph.execute(
            f"MATCH {pattern} WHERE e.joinDate >= TIMESTAMP('{CUTOFF}') "
            "RETURN d.id, e.score ORDER BY d.id",
            access_mode="r",
        )
    )
    assert rows == [[20, 120], [30, 130]]


@pytest.mark.parametrize(
    "rhs,params",
    [
        (f"TIMESTAMP('{CUTOFF}')", {}),
        ("$cutoff", {"cutoff": CUTOFF_MS}),
    ],
)
def test_optional_timestamp_predicate_keeps_unmatched_source(
    timestamp_graph, rhs, params
):
    rows = list(
        timestamp_graph.execute(
            "MATCH (s:SRC) OPTIONAL MATCH (s)-[e:TWOPROP]->(d:DST) "
            f"WHERE e.joinDate > {rhs} RETURN s.id, d.id, e.score ORDER BY s.id",
            access_mode="r",
            parameters=params,
        )
    )
    assert rows == [[1, 30, 130], [2, None, None]]


@pytest.mark.parametrize("label", ["ONEPROP", "TWOPROP", "DATESECOND"])
def test_neighbor_only_timestamp_predicate(timestamp_graph, label):
    rows = list(
        timestamp_graph.execute(
            f"MATCH (s:SRC)-[e:{label}]->(d:DST) WHERE s.id = 1 "
            f"AND e.joinDate > TIMESTAMP('{CUTOFF}') RETURN d.id ORDER BY d.id",
            access_mode="r",
        )
    )
    assert rows == [[30]]


def test_multiple_edge_labels_and_cached_parameter_values(timestamp_graph):
    conn = timestamp_graph
    query = (
        "MATCH (s:SRC)-[e:TWOPROP|DATESECOND]->(d:DST) WHERE s.id = 1 "
        "AND e.joinDate > $cutoff RETURN d.id, e.score ORDER BY d.id, e.score"
    )
    for cutoff, expected in [
        (CUTOFF_MS, [[30, 130], [30, 130]]),
        (CUTOFF_MS + 86400000, []),
        (CUTOFF_MS - 86400000, [[20, 120], [20, 120], [30, 130], [30, 130]]),
    ]:
        assert (
            list(conn.execute(query, access_mode="r", parameters={"cutoff": cutoff}))
            == expected
        )
    literal = query.replace("$cutoff", f"TIMESTAMP('{CUTOFF}')")
    assert list(conn.execute(literal, access_mode="r")) == [[30, 130], [30, 130]]


def test_timestamp_expansion_after_optional_input(timestamp_graph):
    rows = list(
        timestamp_graph.execute(
            "MATCH (s:SRC) OPTIONAL MATCH (s)-[:ONEPROP]->(d:DST) "
            "WITH s, d MATCH (d)<-[e:TWOPROP]-(t:SRC) "
            f"WHERE e.joinDate > TIMESTAMP('{CUTOFF}') "
            "RETURN s.id, d.id, e.score ORDER BY s.id, d.id",
            access_mode="r",
        )
    )
    assert rows == [[1, 30, 130]]


def test_null_timestamp_parameter_does_not_match(timestamp_graph):
    rows = list(
        timestamp_graph.execute(
            "MATCH (s:SRC)-[e:TWOPROP]->(d:DST) WHERE e.joinDate > $cutoff "
            "RETURN d.id, e.score",
            access_mode="r",
            parameters={"cutoff": None},
        )
    )
    assert rows == []
