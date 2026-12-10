"""COUNT/SUM prefix materializations retain anti-join and presence semantics."""

import pytest

from graph_pair import GraphPair


@pytest.fixture
def graphs(tmp_path):
    pair = GraphPair(tmp_path)
    try:
        for statement in (
            "CREATE NODE TABLE P(id INT64 PRIMARY KEY, n INT64 DEFAULT 0, "
            "present BOOL DEFAULT false)",
            "CREATE NODE TABLE T(id INT64 PRIMARY KEY)",
            "CREATE REL TABLE K(FROM P TO P, marker INT64 DEFAULT 0, MANY_MANY)",
            "CREATE REL TABLE I(FROM P TO T, MANY_MANY)",
            "CREATE (:P {id:1}), (:P {id:2}), (:P {id:3}), (:P {id:4})",
            "CREATE (:T {id:1}), (:T {id:2})",
            "MATCH (a:P {id:1}), (b:P {id:2}) CREATE (a)-[:K]->(b)",
            "MATCH (a:P {id:2}), (b:P {id:3}) CREATE (a)-[:K]->(b)",
            "MATCH (a:P {id:3}), (t:T) CREATE (a)-[:I]->(t)",
        ):
            pair.both(statement)
        yield pair
    finally:
        pair.close()


SOURCE = (
    "MATCH (a:P)-[:K]-(b:P)-[:K]-(c:P) "
    "WHERE id(a) <> id(c) AND NOT EXISTS { MATCH (a)-[:K]-(c) } "
    "WITH c, COUNT(*) AS paths "
    "MATCH (c)-[:I]->(t:T) "
    "WITH c AS owner, SUM(paths) AS amount "
    "RETURN owner.id AS id, amount AS n, true AS present"
)
STORED = (
    "MATCH (p:P) WHERE p.present "
    "RETURN p.id AS id, p.n AS n, p.present AS present"
)


def test_count_sum_anti_join_presence_follows_parallel_edges_and_reopen(graphs):
    graphs.fill("FILL P(n, present) FROM (" + SOURCE + ")")
    graphs.assert_stored(SOURCE, STORED)
    assert graphs.execute(1, STORED)[1] == [[3, 2, True]]
    mutations = (
        "MATCH (a:P {id:1}), (b:P {id:2}) CREATE (a)-[:K]->(b)",
        "MATCH (a:P {id:1}), (c:P {id:3}) CREATE (a)-[:K {marker:1}]->(c)",
        "MATCH (a:P {id:1}), (c:P {id:3}) CREATE (a)-[:K {marker:2}]->(c)",
        "MATCH (a:P {id:1})-[e:K {marker:1}]->(c:P {id:3}) DELETE e",
        "MATCH (a:P {id:1})-[e:K {marker:2}]->(c:P {id:3}) DELETE e",
        "MATCH (c:P {id:3})-[e:I]->(:T) DELETE e",
        "MATCH (c:P {id:3}), (t:T {id:1}) CREATE (c)-[:I]->(t)",
    )
    for index, mutation in enumerate(mutations):
        graphs.both(mutation)
        graphs.assert_stored(SOURCE, STORED)
        if index in (1, 4):
            graphs.reopen()
            graphs.assert_stored(SOURCE, STORED)


def test_hidden_count_ignores_old_values_on_previously_absent_groups(graphs):
    graphs.both("MATCH (p:P {id:4}) SET p.n = 999")
    graphs.fill("FILL P(n, present) FROM (" + SOURCE + ")")
    for mutation in (
        "MATCH (b:P {id:2}), (c:P {id:4}) CREATE (b)-[:K]->(c)",
        "MATCH (c:P {id:4}), (t:T {id:1}) CREATE (c)-[:I]->(t)",
    ):
        graphs.both(mutation)
        graphs.assert_stored(SOURCE, STORED)


@pytest.mark.parametrize("aggregation", ["COUNT(paths)", "SUM(paths + 1)"])
def test_non_distributive_count_pipelines_are_rejected(graphs, aggregation):
    invalid = SOURCE.replace("SUM(paths)", aggregation)
    # SUM(paths + 1) already fails the canonical-aggregate check.
    with pytest.raises(Exception, match="Correlated EXISTS FILL|canonical base aggregates"):
        graphs.fill("FILL P(n, present) FROM (" + invalid + ")")


def test_reused_variable_name_does_not_identify_dropped_with_binding(graphs):
    source = (
        "MATCH (a:P)-[:K]->(b:P) "
        "WHERE NOT EXISTS { MATCH (a)-[:K]->(a) } "
        "WITH b, COUNT(*) AS paths "
        "MATCH (a:P)-[:K]->(b) "
        "RETURN b.id, SUM(paths)"
    )
    with pytest.raises(Exception, match="cannot reuse a variable name"):
        graphs.fill("FILL P(n) FROM (" + source + ")")


def test_presence_restores_declared_default_when_group_disappears(graphs):
    graphs.both("ALTER TABLE P ADD bad_present BOOL DEFAULT true")
    graphs.fill("FILL P(n, bad_present) FROM (" + SOURCE + ")")
    graphs.both("MATCH ()-[e:K]->() DELETE e")
    assert graphs.execute(1, "MATCH (p:P) RETURN p.bad_present")[1] == [
        [True], [True], [True], [True]
    ]
