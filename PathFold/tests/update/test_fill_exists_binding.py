"""Graph predicates must be preserved or rejected before a FILL is installed."""

import pytest

from test_fill_base_aggregate_matching import GraphPair


@pytest.fixture
def graphs(tmp_path):
    pair = GraphPair(tmp_path)
    try:
        for statement in (
            "CREATE NODE TABLE A(id INT64 PRIMARY KEY)",
            "CREATE NODE TABLE B(id INT64 PRIMARY KEY, n INT64 DEFAULT 0)",
            "CREATE REL TABLE R(FROM A TO B, MANY_MANY)",
            "CREATE REL TABLE S(FROM A TO B, MANY_MANY)",
            "CREATE (:A {id:1}), (:A {id:2})",
            "CREATE (:B {id:1})",
            "MATCH (a:A), (b:B) CREATE (a)-[:R]->(b)",
            "MATCH (a:A {id:1}), (b:B) CREATE (a)-[:S]->(b)",
        ):
            pair.both(statement)
        yield pair
    finally:
        pair.close()


@pytest.mark.parametrize(
    "predicate",
    [
        "a.id = 2 OR NOT EXISTS { MATCH (a)-[:S]->(b) }",
        "NOT EXISTS { MATCH (a)-[:S]->(local:B) }",
        "NOT EXISTS { MATCH (a)-[:S]->(b) WHERE a.id = 1 }",
        "NOT EXISTS { MATCH (a)-[:S]->(b), (local:A) }",
    ],
)
def test_unsupported_existence_predicates_fail_before_materialization(graphs, predicate):
    with pytest.raises(Exception, match="FILL"):
        graphs.fill(
            "FILL B(n) FROM (MATCH (a:A)-[:R]->(b:B) "
            f"WHERE {predicate} RETURN b.id, COUNT(*))"
        )
    assert graphs.execute(1, "MATCH (b:B) RETURN b.n")[1] == [[0]]
    graphs.both("MATCH (a:A {id:2}), (b:B) CREATE (a)-[:S]->(b)")
    assert graphs.execute(1, "MATCH (b:B) RETURN b.n")[1] == [[0]]


def test_filtered_index_cannot_rewrite_unfiltered_or_different_graph_predicate(graphs, capfd):
    source = (
        "MATCH (a:A)-[:R]->(b:B) "
        "WHERE NOT EXISTS { MATCH (b)<-[:S]-(a) } "
        "RETURN b.id AS id, COUNT(*) AS n"
    )
    graphs.fill("FILL B(n) FROM (" + source + ")")
    graphs.assert_stored(source, "MATCH (b:B) RETURN b.id AS id, b.n AS n")
    for predicate, expected in (
        ("", [[1, 2]]),
        ("WHERE EXISTS { MATCH (a)-[:S]->(b) } ", [[1, 1]]),
        ("WHERE NOT EXISTS { MATCH (a)-[:R]->(b) } ", []),
    ):
        graphs.assert_query(
            capfd,
            "MATCH (a:A)-[:R]->(b:B) " + predicate +
            "RETURN b.id AS id, COUNT(*) AS n",
            expected,
            rewrites=False,
        )


def test_exists_only_edge_is_a_dependency_for_self_and_indirect_cycles(graphs):
    for table in ("D1", "D2"):
        graphs.both(
            f"CREATE REL TABLE {table}(FROM A TO B, n INT64, MANY_MANY)"
        )
    with pytest.raises(Exception, match="cycle"):
        graphs.fill(
            "FILL D1() FROM (MATCH (a:A)-[:R]->(b:B) "
            "WHERE NOT EXISTS { MATCH (a)-[:D1]->(b) } "
            "RETURN a.id, b.id, COUNT(*))"
        )
    assert graphs.execute(1, "MATCH ()-[e:D1]->() RETURN COUNT(*)")[1] == [[0]]
    graphs.fill(
        "FILL D1() FROM (MATCH (a:A)-[:R]->(b:B) "
        "WHERE NOT EXISTS { MATCH (a)-[:D2]->(b) } "
        "RETURN a.id, b.id, COUNT(*))"
    )
    with pytest.raises(Exception, match="cycle"):
        graphs.fill(
            "FILL D2() FROM (MATCH (a:A)-[:R]->(b:B) "
            "WHERE EXISTS { MATCH (a)-[:D1]->(b) } "
            "RETURN a.id, b.id, COUNT(*))"
        )
    assert graphs.execute(1, "MATCH ()-[e:D2]->() RETURN COUNT(*)")[1] == [[0]]


def test_subquery_label_restriction_does_not_drop_other_outer_labels(graphs):
    for statement in (
        "CREATE NODE TABLE X(id INT64 PRIMARY KEY)",
        "CREATE REL TABLE T(FROM X TO B, MANY_MANY)",
        "CREATE (:X {id:1})",
        "MATCH (x:X), (b:B) CREATE (x)-[:T]->(b)",
    ):
        graphs.both(statement)
    source = (
        "MATCH (a:A:X)-[:R|T]->(b:B) "
        "WHERE NOT EXISTS { MATCH (a)-[:S]->(b) } "
        "RETURN b.id AS id, COUNT(*) AS n"
    )
    assert graphs.execute(0, source)[1] == [[1, 2]]
    graphs.fill("FILL B(n) FROM (" + source + ")")
    stored = "MATCH (b:B) RETURN b.id AS id, b.n AS n"
    graphs.assert_stored(source, stored)
    graphs.both("MATCH (a:A {id:2}), (b:B) CREATE (a)-[:S]->(b)")
    graphs.assert_stored(source, stored)
    graphs.reopen()
    graphs.assert_stored(source, stored)


def test_disconnected_outer_pattern_is_not_installed_with_partial_maintenance(graphs):
    with pytest.raises(Exception, match="connected outer MATCH"):
        graphs.fill(
            "FILL B(n) FROM (MATCH (a:A)-[:R]->(b:B), "
            "(other:A)-[:R]->(second:B) "
            "WHERE NOT EXISTS { MATCH (other)-[:S]->(b) } "
            "RETURN b.id, COUNT(*))"
        )
    assert graphs.execute(1, "MATCH (b:B) RETURN b.n")[1] == [[0]]


@pytest.mark.parametrize("negation", ["", "NOT "])
@pytest.mark.parametrize("transitive", [False, True])
def test_outer_and_derived_exists_dependencies_follow_each_mutation_image(graphs, negation, transitive):
    graphs.both("CREATE REL TABLE D(FROM A TO B, n INT64, MANY_MANY)")
    if transitive:
        graphs.both("CREATE REL TABLE P(FROM A TO B, n INT64, MANY_MANY)")
        for side in (0, 1):
            graphs.execute(
                side,
                "FILL P() FROM (MATCH (a:A)-[:R]->(b:B) "
                "RETURN a.id, b.id, COUNT(*))",
                update=True,
            )
    edge = "P" if transitive else "R"
    derived = (
        f"FILL D() FROM (MATCH (a:A)-[:{edge}]->(b:B) "
        "RETURN a.id, b.id, COUNT(*))"
    )
    # Both databases need the derived relation, but only the indexed side has
    # the EXISTS aggregate. Their source query therefore observes the same D.
    for side in (0, 1):
        graphs.execute(side, derived, update=True)
    source = (
        "MATCH (a:A)-[:R]->(b:B) "
        f"WHERE {negation}EXISTS {{ MATCH (a)-[:D]->(b) }} "
        "RETURN b.id AS id, COUNT(*) AS n"
    )
    graphs.fill("FILL B(n) FROM (" + source + ")")
    stored = "MATCH (b:B) WHERE b.n > 0 RETURN b.id AS id, b.n AS n"
    graphs.assert_stored(source, stored)
    for update in (
        "CREATE (:A {id:3})",
        "MATCH (a:A {id:3}), (b:B) CREATE (a)-[:R]->(b)",
        "MATCH (a:A {id:1})-[r:R]->() DELETE r",
        "MATCH (a:A {id:3}), (b:B) CREATE (a)-[:R]->(b)",
        "MATCH (a:A {id:3})-[r:R]->() DELETE r",
        "MATCH (a:A {id:2})-[r:R]->() DELETE r",
    ):
        graphs.both(update)
        graphs.assert_stored(source, stored)
