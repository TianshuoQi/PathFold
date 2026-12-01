#!/usr/bin/env python3

from neug.database import Database


def test_full_edge_constant_update_uses_batch_path_and_preserves_fallback(tmp_path):
    db_dir = tmp_path / "batch_update_edge_properties"
    db_dir.mkdir()
    db = Database(db_path=str(db_dir), mode="w", max_thread_num=4)
    conn = db.connect()

    conn.execute("CREATE NODE TABLE SRC(id INT64, PRIMARY KEY(id));")
    conn.execute("CREATE NODE TABLE DST(id INT64, PRIMARY KEY(id));")
    conn.execute("CREATE REL TABLE LINK(FROM SRC TO DST, score INT64, weight DOUBLE);")
    conn.execute("CREATE (:SRC {id: 1}), (:SRC {id: 2});")
    conn.execute("CREATE (:DST {id: 10}), (:DST {id: 20});")
    conn.execute(
        "MATCH (src:SRC), (dst:DST) "
        "CREATE (src)-[:LINK {score: src.id, weight: dst.id}]->(dst);"
    )

    conn.execute(
        "MATCH (:SRC)-[edge:LINK]->(:DST) " "SET edge.score = 7, edge.weight = 2.5;"
    )
    assert list(
        conn.execute(
            "MATCH (src:SRC)-[edge:LINK]->(dst:DST) "
            "RETURN src.id, dst.id, edge.score, edge.weight "
            "ORDER BY src.id, dst.id;",
            access_mode="r",
        )
    ) == [
        [1, 10, 7, 2.5],
        [1, 20, 7, 2.5],
        [2, 10, 7, 2.5],
        [2, 20, 7, 2.5],
    ]

    conn.execute(
        "MATCH (src:SRC)-[edge:LINK]->(:DST) " "WHERE src.id = 1 SET edge.score = 9;"
    )

    conn.execute(
        "MATCH (:SRC)-[edge:LINK]->(:DST) SET edge.score = edge.score + 1;"
    )

    assert list(
        conn.execute(
            "MATCH (src:SRC)-[edge:LINK]->(dst:DST) "
            "RETURN src.id, dst.id, edge.score, edge.weight "
            "ORDER BY src.id, dst.id;",
            access_mode="r",
        )
    ) == [
        [1, 10, 10, 2.5],
        [1, 20, 10, 2.5],
        [2, 10, 8, 2.5],
        [2, 20, 8, 2.5],
    ]

    conn.close()
    db.close()
