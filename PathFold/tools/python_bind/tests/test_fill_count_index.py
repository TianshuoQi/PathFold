#!/usr/bin/env python3
"""A node FILL that stores a count is used only with a column wide enough for it."""

import pytest

from neug.database import Database


def test_node_fill_count_index_uses_returned_target_node(tmp_path):
    db_dir = str(tmp_path / "node_fill_count_index_target")
    db = Database(db_path=db_dir, mode="w")
    conn = db.connect()
    try:
        conn.execute("CREATE NODE TABLE Node(id INT64, PRIMARY KEY(id));")
        conn.execute("CREATE REL TABLE CONNECTED(FROM Node TO Node);")
        for i in range(1, 8):
            conn.execute(f"CREATE (n:Node {{id: {i}}});")
        for src, dst in [
            (1, 3),
            (2, 3),
            (3, 4),
            (4, 5),
            (1, 2),
            (2, 4),
            (3, 5),
            (5, 6),
            (6, 7),
            (4, 6),
        ]:
            conn.execute(
                f"MATCH (a:Node {{id:{src}}}), (b:Node {{id:{dst}}}) "
                "CREATE (a)-[:CONNECTED]->(b);"
            )

        query = (
            "MATCH (n1:Node)-[:CONNECTED]->(n2:Node)-[:CONNECTED]->(n3:Node)"
            "-[:CONNECTED]->(n4:Node)-[:CONNECTED]->(n5:Node) RETURN count(*);"
        )
        baseline = list(conn.execute(query))

        conn.execute("ALTER TABLE Node ADD cnt INT64 DEFAULT 0;")
        conn.execute(
            "FILL Node(cnt) FROM ("
            "MATCH (n1:Node)-[:CONNECTED]->(n2:Node)-[:CONNECTED]->(n3:Node) "
            "RETURN n3.id, count(*) as cnt);"
        )

        optimized = list(conn.execute(query))
        assert baseline == [[13]]
        assert optimized == baseline
    finally:
        conn.close()
        db.close()


def test_node_fill_count_index_rejects_narrow_count_column(tmp_path):
    db_dir = str(tmp_path / "node_fill_count_index_narrow_count")
    db = Database(db_path=db_dir, mode="w")
    conn = db.connect()
    try:
        conn.execute("CREATE NODE TABLE Node(id INT64, PRIMARY KEY(id));")
        conn.execute("CREATE REL TABLE CONNECTED(FROM Node TO Node);")
        for i in range(1, 9):
            conn.execute(f"CREATE (n:Node {{id: {i}}});")
        for src, dst in [
            (1, 3),
            (2, 3),
            (3, 4),
            (4, 5),
            (1, 2),
            (2, 4),
            (3, 5),
            (5, 6),
            (6, 7),
            (4, 6),
            (7, 8),
            (5, 7),
        ]:
            conn.execute(
                f"MATCH (a:Node {{id:{src}}}), (b:Node {{id:{dst}}}) "
                "CREATE (a)-[:CONNECTED]->(b);"
            )

        query = (
            "MATCH (n1:Node)-[:CONNECTED]->(n2:Node)-[:CONNECTED]->(n3:Node)"
            "-[:CONNECTED]->(n4:Node)-[:CONNECTED]->(n5:Node)"
            "-[:CONNECTED]->(n6:Node) RETURN count(*);"
        )
        baseline = list(conn.execute(query))

        conn.execute("ALTER TABLE Node ADD cnt INT DEFAULT 0;")
        # An INT32 column cannot hold an INT64 count: the FILL is refused.
        with pytest.raises(RuntimeError, match="differs from source type"):
            conn.execute(
                "FILL Node(cnt) FROM ("
                "MATCH (n1:Node)-[:CONNECTED]->(n2:Node)-[:CONNECTED]->(n3:Node) "
                "RETURN n3.id, count(*) as cnt);"
            )

        optimized = list(conn.execute(query))
        assert baseline == [[18]]
        assert optimized == baseline
    finally:
        conn.close()
        db.close()
