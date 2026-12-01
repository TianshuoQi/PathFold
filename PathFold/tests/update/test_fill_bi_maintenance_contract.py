"""BI maintenance regressions for typed predicates and retractable summaries."""

import pytest
from neug import Database


@pytest.fixture
def query(tmp_path, monkeypatch):
    monkeypatch.setenv("NEUG_ALLOW_LEGACY_FILL_EXPRESSIONS", "1")
    monkeypatch.setenv("NEUG_DISABLE_INDEX_REWRITE", "1")
    db = Database(db_path=str(tmp_path / "db"), mode="w")
    connection = db.connect()

    def execute(statement, mode=""):
        return list(connection.execute(statement, access_mode=mode))

    def reopen():
        nonlocal db, connection
        connection.close()
        db.close()
        db = Database(db_path=str(tmp_path / "db"), mode="w")
        connection = db.connect()

    execute.reopen = reopen
    yield execute
    connection.close()
    db.close()


def test_multilabel_timestamp_predicate_tracks_each_concrete_property_id(query):
    for statement in (
        "CREATE NODE TABLE P(id INT64, n INT64 DEFAULT 0, PRIMARY KEY(id))",
        "CREATE NODE TABLE POST(id INT64, creationDate TIMESTAMP, PRIMARY KEY(id))",
        "CREATE NODE TABLE COMMENT(id INT64, extra INT64, creationDate TIMESTAMP, PRIMARY KEY(id))",
        "CREATE REL TABLE AUTHOR(FROM POST TO P, FROM COMMENT TO P)",
        "CREATE (:P {id:1})",
        "CREATE (:POST {id:1,creationDate:TIMESTAMP('2012-11-29 00:00:00')})",
        "CREATE (:COMMENT {id:1,extra:7,creationDate:TIMESTAMP('2012-12-01 00:00:00')})",
        "MATCH (m:POST), (p:P) CREATE (m)-[:AUTHOR]->(p)",
        "MATCH (m:COMMENT), (p:P) CREATE (m)-[:AUTHOR]->(p)",
        "FILL P(n) FROM (MATCH (m:POST:COMMENT)-[:AUTHOR]->(p:P) "
        "WHERE m.creationDate<TIMESTAMP('2012-11-30 00:00:00') RETURN p.id,COUNT(m))",
    ):
        query(statement)
    assert query("MATCH (p:P) RETURN p.n") == [[1]]
    query("MATCH (m:COMMENT) SET m.creationDate=TIMESTAMP('2012-11-29 00:00:00')", "u")
    assert query("MATCH (p:P) RETURN p.n") == [[2]]
    query("MATCH (m:POST) SET m.creationDate=TIMESTAMP('2012-12-01 00:00:00')", "u")
    assert query("MATCH (p:P) RETURN p.n") == [[1]]
    query("MATCH (m:COMMENT)-[r:AUTHOR]->() DELETE r", "u")
    assert query("MATCH (p:P) RETURN p.n") == [[0]]
    query("MATCH (m:POST) SET m.creationDate=TIMESTAMP('2012-11-29 00:00:00')", "u")
    assert query("MATCH (p:P) RETURN p.n") == [[1]]


def test_exact_half_sum_and_count_finalizers_retract_to_carrier_defaults(query):
    for statement in (
        "CREATE NODE TABLE P(id INT64, PRIMARY KEY(id))",
        "CREATE NODE TABLE M(id INT64, PRIMARY KEY(id))",
        "CREATE REL TABLE K(FROM P TO P, weight DOUBLE DEFAULT 1.0, score DOUBLE DEFAULT 10000000000000.0, MANY_MANY)",
        "CREATE REL TABLE R(FROM P TO M)",
        "CREATE REL TABLE S(FROM M TO P)",
        "CREATE (:P {id:1}), (:P {id:2}), (:M {id:1}), (:M {id:2}), (:M {id:3})",
        "MATCH (p:P {id:1}), (q:P {id:2}) CREATE (p)-[:K]->(q)",
        "MATCH (p:P {id:1}), (m:M) WHERE m.id<3 CREATE (p)-[:R]->(m)",
        "MATCH (m:M), (q:P {id:2}) WHERE m.id<3 CREATE (m)-[:S]->(q)",
        "FILL K(weight) FROM (MATCH (p:P)-[:K]->(q:P), (p)-[:R]->(m:M)-[:S]->(q) "
        "RETURN p.id,q.id,1.0/(SUM(CASE WHEN m.id=1 THEN 1.0 ELSE 0.5 END)+1.0))",
        "FILL K(score) FROM (MATCH (p:P)-[:K]->(q:P), (p)-[:R]->(m:M)-[:S]->(q) "
        "RETURN p.id,q.id,CASE WHEN ROUND(40.0-SQRT(COUNT(m)),0)>1.0 "
        "THEN ROUND(40.0-SQRT(COUNT(m)),0) ELSE 1.0 END)",
    ):
        query(statement)
    assert query("MATCH ()-[k:K]->() RETURN k.weight,k.score") == [[0.4, 39.0]]
    query.reopen()
    assert query("MATCH ()-[k:K]->() RETURN k.weight,k.score") == [[0.4, 39.0]]
    query("MATCH (p:P {id:1}), (m:M {id:3}) CREATE (p)-[:R]->(m)", "u")
    query("MATCH (m:M {id:3}), (q:P {id:2}) CREATE (m)-[:S]->(q)", "u")
    assert query("MATCH ()-[k:K]->() RETURN k.weight,k.score") == [[1.0 / 3.0, 38.0]]
    query("MATCH (m:M {id:1}) DETACH DELETE m", "u")
    assert query("MATCH ()-[k:K]->() RETURN k.weight,k.score") == [[0.5, 39.0]]
    query("MATCH ()-[r:R]->() DELETE r", "u")
    assert query("MATCH ()-[k:K]->() RETURN k.weight,k.score") == [[1.0, 10000000000000.0]]
    query("MATCH (p:P {id:1}), (m:M {id:2}) CREATE (p)-[:R]->(m)", "u")
    assert query("MATCH ()-[k:K]->() RETURN k.weight,k.score") == [[2.0 / 3.0, 39.0]]


def test_zero_hop_shortcut_tracks_vertex_create_copy_and_delete(query, tmp_path):
    for statement in (
        "CREATE NODE TABLE Root(id INT64, n INT64 DEFAULT 0, PRIMARY KEY(id))",
        "CREATE NODE TABLE Leaf(id INT64, PRIMARY KEY(id))",
        "CREATE REL TABLE Reply(FROM Leaf TO Leaf, FROM Leaf TO Root)",
        "CREATE REL TABLE Reach(FROM Leaf TO Root, FROM Root TO Root)",
        "CREATE (:Root {id:0})",
        "FILL Reach() FROM (MATCH (root:Root)<-[:Reply*0..]-(v:Leaf:Root) "
        "RETURN v.id,root.id)",
    ):
        query(statement)

    def roots():
        return query("MATCH (root:Root) RETURN root.id,root.n ORDER BY root.id")

    vertices = tmp_path / "roots.csv"
    vertices.write_text("id,n\n2,0\n3,0\n")
    query(f'COPY Root FROM "{vertices}" (header=true, delimiter=",")', "u")
    assert query(
        "MATCH (src:Root)-[:Reach]->(dst:Root) "
        "RETURN src.id,dst.id ORDER BY src.id"
    ) == [[0, 0], [2, 2], [3, 3]]
    # COPY supplies all vertex properties, so install the owned count only
    # afterwards; subsequent CREATE initializes it through maintenance.
    query(
        "FILL Root(n) FROM (MATCH (v:Leaf:Root)-[:Reach]->(root:Root) "
        "RETURN root.id,COUNT(*))"
    )
    assert roots() == [[0, 1], [2, 1], [3, 1]]
    query("CREATE (:Root {id:1})", "u")
    assert roots() == [[0, 1], [1, 1], [2, 1], [3, 1]]
    query("MATCH (root:Root {id:1}) DETACH DELETE root", "u")
    assert roots() == [[0, 1], [2, 1], [3, 1]]
    assert query(
        "MATCH (src:Root)-[:Reach]->(dst:Root) "
        "RETURN src.id,dst.id ORDER BY src.id"
    ) == [[0, 0], [2, 2], [3, 3]]


@pytest.mark.parametrize("disable_anchored", [False, True])
def test_creator_likes_degree_ignores_deleted_witnesses(
    query, monkeypatch, disable_anchored
):
    # The optimized delta pipeline and the legacy two-hop fallback must both
    # count visible relationships. Deleted LIKES slots remain in the CSR.
    monkeypatch.delenv("NEUG_STRICT_DELTA_DEGREE_VISIBILITY", raising=False)
    if disable_anchored:
        monkeypatch.setenv("NEUG_DISABLE_ANCHORED_FILL_MAINTENANCE", "1")
    else:
        monkeypatch.delenv("NEUG_DISABLE_ANCHORED_FILL_MAINTENANCE", raising=False)
    for statement in (
        "CREATE NODE TABLE PERSON(id INT64, likeCount INT64 DEFAULT 0, PRIMARY KEY(id))",
        "CREATE NODE TABLE POST(id INT64, PRIMARY KEY(id))",
        "CREATE NODE TABLE COMMENT(id INT64, PRIMARY KEY(id))",
        "CREATE REL TABLE HASCREATOR(FROM POST TO PERSON, FROM COMMENT TO PERSON)",
        "CREATE REL TABLE LIKES(FROM PERSON TO POST, FROM PERSON TO COMMENT)",
        "CREATE (:PERSON {id:1}), (:PERSON {id:2}), (:POST {id:10})",
        "MATCH (m:POST), (p:PERSON {id:1}) CREATE (m)-[:HASCREATOR]->(p)",
        "MATCH (p:PERSON), (m:POST) CREATE (p)-[:LIKES]->(m)",
        "FILL PERSON(likeCount) FROM (MATCH (creator:PERSON)<-[:HASCREATOR]-"
        "(message:COMMENT:POST)<-[:LIKES]-(liker:PERSON) "
        "RETURN creator.id,COUNT(liker))",
    ):
        query(statement)

    def counts():
        return query("MATCH (p:PERSON) RETURN p.id,p.likeCount ORDER BY p.id")

    assert counts() == [[1, 2], [2, 0]]
    query("MATCH (:PERSON {id:1})-[like:LIKES]->(:POST) DELETE like", "u")
    assert counts() == [[1, 1], [2, 0]]
    query("MATCH (:POST)-[creator:HASCREATOR]->() DELETE creator", "u")
    assert counts() == [[1, 0], [2, 0]]
    query("MATCH (m:POST), (p:PERSON {id:1}) CREATE (m)-[:HASCREATOR]->(p)", "u")
    assert counts() == [[1, 1], [2, 0]]
    query("MATCH (:PERSON)-[like:LIKES]->(:POST) DELETE like", "u")
    assert counts() == [[1, 0], [2, 0]]
    query("MATCH (:POST)-[creator:HASCREATOR]->() DELETE creator", "u")
    assert counts() == [[1, 0], [2, 0]]
