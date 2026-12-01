"""Independent recomputation oracle for correlated FILL semijoins/antijoins."""

import pytest

from test_fill_base_aggregate_matching import GraphPair


@pytest.fixture
def graphs(tmp_path):
    pair = GraphPair(tmp_path)
    try:
        for statement in (
            "CREATE NODE TABLE A(id INT64 PRIMARY KEY, x INT64 DEFAULT 2)",
            "CREATE NODE TABLE B(id INT64 PRIMARY KEY, n INT64 DEFAULT 0)",
            "CREATE REL TABLE R(FROM A TO B, MANY_MANY)",
            "CREATE REL TABLE S(FROM A TO B, k INT64 DEFAULT 0, MANY_MANY)",
            "CREATE (:A {id:1}), (:A {id:2}), (:A {id:3})",
            "CREATE (:B {id:1}), (:B {id:2})",
            "MATCH (a:A {id:1}), (b:B {id:1}) CREATE (a)-[:R]->(b)",
            "MATCH (a:A {id:1}), (b:B {id:1}) CREATE (a)-[:R]->(b)",
            "MATCH (a:A {id:2}), (b:B {id:1}) CREATE (a)-[:R]->(b)",
            "MATCH (a:A {id:3}), (b:B {id:2}) CREATE (a)-[:R]->(b)",
            "MATCH (a:A {id:1}), (b:B {id:1}) CREATE (a)-[:S {k:1}]->(b)",
            "MATCH (a:A {id:1}), (b:B {id:1}) CREATE (a)-[:S {k:2}]->(b)",
        ):
            pair.both(statement)
        yield pair
    finally:
        pair.close()


@pytest.mark.parametrize("negation", ["", "NOT "])
@pytest.mark.parametrize("edge", ["-[:S]->", "-[:S]-"])
def test_exists_fill_preserves_outer_bag_and_survives_reopen(graphs, negation, edge):
    source = (
        "MATCH (a:A)-[:R]->(b:B) "
        f"WHERE {negation}EXISTS {{ MATCH (a){edge}(b) }} "
        "RETURN b.id AS id, COUNT(*) AS n"
    )
    expected = [(1, 1), (2, 1)] if negation else [(1, 2)]
    assert sorted(map(tuple, graphs.execute(0, source)[1])) == expected
    graphs.fill("FILL B(n) FROM (" + source + ")")
    stored = "MATCH (b:B) WHERE b.n > 0 RETURN b.id AS id, b.n AS n"
    graphs.assert_stored(source, stored)
    graphs.reopen()
    graphs.assert_stored(source, stored)

    for statement in (
        # Removing one of two witnesses does not change existence.
        "MATCH ()-[s:S {k:1}]->() DELETE s",
        # Removing the last witness changes all two parallel outer rows.
        "MATCH ()-[s:S {k:2}]->() DELETE s",
        "MATCH (a:A {id:2}), (b:B {id:1}) CREATE (a)-[:S {k:3}]->(b)",
        "MATCH (a:A {id:2}), (b:B {id:1}) CREATE (a)-[:S {k:4}]->(b)",
        "MATCH (a:A {id:3}), (b:B {id:2}) CREATE (a)-[:R]->(b)",
        # One physical batch affects more than one target group.
        "MATCH (a:A)-[:R]->(b:B) CREATE (a)-[:S]->(b)",
        "MATCH ()-[s:S]->() DELETE s",
        "MATCH (:A {id:1})-[r:R]->(:B) DELETE r",
        "MATCH (a:A {id:1}), (b:B {id:1}) CREATE (a)-[:R]->(b)",
    ):
        graphs.both(statement)
        graphs.assert_stored(source, stored)
    graphs.reopen()
    graphs.assert_stored(source, stored)


@pytest.mark.parametrize("negation", ["", "NOT "])
def test_scalar_predicate_changes_respect_exists(graphs, negation):
    source = (
        "MATCH (a:A)-[:R]->(b:B) "
        f"WHERE a.x > 0 AND {negation}EXISTS {{ MATCH (a)-[:S]->(b) }} "
        "RETURN b.id AS id, COUNT(*) AS n"
    )
    graphs.fill("FILL B(n) FROM (" + source + ")")
    stored = "MATCH (b:B) WHERE b.n > 0 RETURN b.id AS id, b.n AS n"
    for statement in (
        "MATCH (a:A {id:1}) SET a.x=-1",
        "MATCH (a:A {id:2}) SET a.x=-1",
        "MATCH ()-[s:S]->() DELETE s",
        "MATCH (a:A) SET a.x=3",
        "MATCH (a:A {id:2}), (b:B {id:1}) CREATE (a)-[:S]->(b)",
        "MATCH (a:A {id:2}) SET a.x=-2",
        "MATCH (a:A {id:2}) SET a.x=2",
    ):
        graphs.both(statement)
        graphs.assert_stored(source, stored)


@pytest.mark.parametrize("negation", ["", "NOT "])
@pytest.mark.parametrize("nullable_count", [False, True])
def test_derived_aggregate_group_disappears_and_returns(graphs, negation, nullable_count):
    graphs.both("CREATE REL TABLE AB(FROM A TO B, s INT64, n INT64, MANY_MANY)")
    count = "COUNT(CASE WHEN a.x > 0 THEN a.x ELSE NULL END)" if nullable_count else "COUNT(*)"
    source = (
        "MATCH (a:A)-[:R]->(b:B) "
        f"WHERE {negation}EXISTS {{ MATCH (a)-[:S]->(b) }} "
        f"RETURN a.id AS aid, b.id AS bid, SUM(a.x) AS s, {count} AS n"
    )
    stored = (
        "MATCH (a:A)-[i:AB]->(b:B) "
        "RETURN a.id AS aid, b.id AS bid, i.s AS s, i.n AS n"
    )
    graphs.fill("FILL AB() FROM (" + source + ")")
    graphs.assert_stored(source, stored)
    for statement in (
        "MATCH ()-[s:S {k:1}]->() DELETE s",
        "MATCH ()-[s:S {k:2}]->() DELETE s",
        "MATCH (a:A) SET a.x=7",
        "MATCH (a:A)-[:R]->(b:B) CREATE (a)-[:S]->(b)",
        "MATCH (a:A) SET a.x=-2",
        "MATCH ()-[s:S]->() DELETE s",
        "MATCH (a:A {id:1}), (b:B {id:1}) CREATE (a)-[:R]->(b)",
        "MATCH (a:A {id:2}) DETACH DELETE a",
    ):
        graphs.both(statement)
        graphs.assert_stored(source, stored)
    graphs.reopen()
    graphs.assert_stored(source, stored)


def test_insert_and_bulk_copy_notify_inner_edge_dependency(graphs, tmp_path):
    source = (
        "MATCH (a:A)-[:R]->(b:B) "
        "WHERE NOT EXISTS { MATCH (a)-[:S]->(b) } "
        "RETURN b.id AS id, COUNT(*) AS n"
    )
    stored = "MATCH (b:B) WHERE b.n > 0 RETURN b.id AS id, b.n AS n"
    graphs.fill("FILL B(n) FROM (" + source + ")")
    for side in (0, 1):
        list(graphs.connections[side].execute(
            "MATCH (a:A {id:2}), (b:B {id:1}) CREATE (a)-[:S {k:8}]->(b)",
            access_mode="i",
        ))
    graphs.assert_stored(source, stored)
    edges = tmp_path / "inner.csv"
    edges.write_text("src,dst,k\n3,2,9\n3,2,10\n")
    graphs.both(f'COPY S FROM "{edges}" (header=true, delimiter=",")')
    graphs.assert_stored(source, stored)
    graphs.both("MATCH ()-[s:S]->() DELETE s")
    graphs.assert_stored(source, stored)


def test_conjoined_existence_predicates_have_independent_witnesses(graphs):
    graphs.both("CREATE REL TABLE U(FROM A TO B, MANY_MANY)")
    source = (
        "MATCH (a:A)-[:R]->(b:B) "
        "WHERE EXISTS { MATCH (a)-[:S]->(b) } "
        "AND NOT EXISTS { MATCH (a)-[:U]->(b) } "
        "RETURN b.id AS id, COUNT(*) AS n"
    )
    stored = "MATCH (b:B) WHERE b.n > 0 RETURN b.id AS id, b.n AS n"
    graphs.fill("FILL B(n) FROM (" + source + ")")
    for statement in (
        "MATCH (a:A {id:1}), (b:B {id:1}) CREATE (a)-[:U]->(b)",
        "MATCH (a:A {id:2}), (b:B {id:1}) CREATE (a)-[:S]->(b)",
        "MATCH ()-[s:S]->() DELETE s",
        "MATCH ()-[u:U]->() DELETE u",
        "MATCH (a:A)-[:R]->(b:B) CREATE (a)-[:S]->(b)",
    ):
        graphs.both(statement)
        graphs.assert_stored(source, stored)
    graphs.reopen()
    graphs.assert_stored(source, stored)


@pytest.mark.parametrize("negation", ["", "NOT "])
def test_vertices_created_after_fill_participate_in_both_sides(graphs, negation):
    source = (
        "MATCH (a:A)-[:R]->(b:B) "
        f"WHERE {negation}EXISTS {{ MATCH (a)-[:S]->(b) }} "
        "RETURN b.id AS id, COUNT(*) AS n"
    )
    stored = "MATCH (b:B) WHERE b.n > 0 RETURN b.id AS id, b.n AS n"
    graphs.fill("FILL B(n) FROM (" + source + ")")
    for statement in (
        "CREATE (:A {id:4}), (:B {id:3})",
        "MATCH (a:A {id:4}), (b:B {id:3}) CREATE (a)-[:R]->(b)",
        "MATCH (a:A {id:4}), (b:B {id:1}) CREATE (a)-[:R]->(b)",
        "MATCH (a:A {id:4})-[:R]->(b:B) CREATE (a)-[:S]->(b)",
        "MATCH (a:A {id:4})-[s:S]->() DELETE s",
        "MATCH (b:B {id:3}) DETACH DELETE b",
    ):
        graphs.both(statement)
        graphs.assert_stored(source, stored)


@pytest.mark.parametrize("direction", ["->", "-"])
def test_outer_and_anti_edge_share_type_and_batch(graphs, direction):
    for statement in (
        "CREATE NODE TABLE N(id INT64 PRIMARY KEY, n INT64 DEFAULT 0)",
        "CREATE REL TABLE T(FROM N TO N, k INT64 DEFAULT 0, MANY_MANY)",
        "CREATE (:N {id:1}), (:N {id:2}), (:N {id:3}), (:N {id:4})",
        "MATCH (a:N {id:1}), (b:N {id:2}) CREATE (a)-[:T]->(b)",
        "MATCH (a:N {id:2}), (b:N {id:3}) CREATE (a)-[:T]->(b)",
    ):
        graphs.both(statement)
    source = (
        f"MATCH (a:N)-[:T]{direction}(b:N)-[:T]{direction}(c:N) "
        f"WHERE id(a) <> id(c) AND NOT EXISTS {{ MATCH (a)-[:T]{direction}(c) }} "
        "RETURN c.id AS id, COUNT(*) AS n"
    )
    stored = "MATCH (c:N) WHERE c.n > 0 RETURN c.id AS id, c.n AS n"
    graphs.fill("FILL N(n) FROM (" + source + ")")
    graphs.assert_stored(source, stored)
    for statement in (
        "MATCH (a:N {id:1}), (c:N {id:3}) CREATE (a)-[:T {k:1}]->(c)",
        "MATCH (a:N {id:1}), (c:N {id:3}) CREATE (a)-[:T {k:2}]->(c)",
        "MATCH ()-[t:T {k:1}]->() DELETE t",
        "MATCH ()-[t:T {k:2}]->() DELETE t",
        "MATCH (a:N {id:3}), (b:N {id:4}) CREATE (a)-[:T]->(b), (a)-[:T]->(b)",
        "MATCH (a:N {id:2}) CREATE (a)-[:T]->(a)",
        "MATCH (a:N {id:4}), (b:N {id:1}) CREATE (a)-[:T]->(b)",
        "MATCH (a:N {id:2}) DETACH DELETE a",
        "MATCH ()-[t:T]->() DELETE t",
    ):
        graphs.both(statement)
        graphs.assert_stored(source, stored)
    graphs.reopen()
    graphs.assert_stored(source, stored)


def test_exists_with_prefix_keeps_the_anti_join_before_aggregation(graphs):
    source = (
        "MATCH (a:A)-[:R]->(b:B) "
        "WHERE NOT EXISTS { MATCH (a)-[:S]->(b) } "
        "WITH b, COUNT(*) AS paths "
        "RETURN b.id AS id, paths AS n"
    )
    graphs.fill("FILL B(n) FROM (" + source + ")")
    graphs.assert_stored(source, "MATCH (b:B) RETURN b.id AS id, b.n AS n")
