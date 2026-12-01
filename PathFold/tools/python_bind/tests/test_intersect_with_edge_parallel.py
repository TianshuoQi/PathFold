#!/usr/bin/env python3

from neug.database import Database


FANOUT = 182


def create_nodes(conn, label, identifiers):
    values = ",".join(f"(:{label} {{id: {identifier}}})" for identifier in identifiers)
    conn.execute("CREATE " + values + ";")


def build_and_fill(tmp_path, name, max_thread_num):
    db_dir = tmp_path / name
    db_dir.mkdir()
    db = Database(db_path=str(db_dir), mode="w", max_thread_num=max_thread_num)
    conn = db.connect()
    conn.execute("CREATE NODE TABLE SEED(id INT64, PRIMARY KEY(id));")
    conn.execute("CREATE NODE TABLE X(id INT64, PRIMARY KEY(id));")
    conn.execute("CREATE NODE TABLE Y(id INT64, PRIMARY KEY(id));")
    conn.execute("CREATE NODE TABLE COMMON(id INT64, PRIMARY KEY(id));")
    conn.execute("CREATE REL TABLE SX(FROM SEED TO X);")
    conn.execute("CREATE REL TABLE SY(FROM SEED TO Y);")
    conn.execute(
        "CREATE REL TABLE L(FROM X TO COMMON, score INT64, "
        "filteredScore INT64, enabled INT64);"
    )
    conn.execute("CREATE REL TABLE R(FROM Y TO COMMON);")
    conn.execute("CREATE REL TABLE LD(FROM X TO COMMON);")
    conn.execute("CREATE REL TABLE RD(FROM Y TO COMMON);")
    create_nodes(conn, "SEED", [1])
    create_nodes(conn, "COMMON", [1])
    create_nodes(conn, "X", range(FANOUT))
    create_nodes(conn, "Y", range(FANOUT))
    conn.execute("MATCH (s:SEED), (x:X) CREATE (s)-[:SX]->(x);")
    conn.execute("MATCH (s:SEED), (y:Y) CREATE (s)-[:SY]->(y);")
    conn.execute(
        "MATCH (x:X), (c:COMMON) "
        "CREATE (x)-[:L {score: 0, filteredScore: 0, enabled: 1}]->(c);"
    )
    conn.execute("MATCH (y:Y), (c:COMMON) CREATE (y)-[:R]->(c);")
    conn.execute("MATCH (x:X), (c:COMMON) CREATE (x)-[:LD]->(c);")
    conn.execute("MATCH (y:Y), (c:COMMON) CREATE (y)-[:RD]->(c);")
    conn.execute("MATCH (x:X), (c:COMMON) WHERE x.id = 0 CREATE (x)-[:LD]->(c);")
    conn.execute("MATCH (y:Y), (c:COMMON) WHERE y.id = 0 CREATE (y)-[:RD]->(c);")

    conn.execute(
        "FILL L(score) FROM ("
        "MATCH (seed:SEED)-[:SX]->(x:X), (seed)-[:SY]->(y:Y), "
        "(x)-[kept:L]->(common:COMMON), (y)-[:R]->(common) "
        "RETURN x.id, common.id, count(y));"
    )
    conn.execute(
        "FILL L(filteredScore) FROM ("
        "MATCH (seed:SEED)-[:SX]->(x:X), (seed)-[:SY]->(y:Y), "
        "(x)-[kept:L]->(common:COMMON), (y)-[:R]->(common) "
        "WHERE kept.enabled = 1 "
        "RETURN x.id, common.id, count(y));"
    )
    ordinary_result = list(
        conn.execute(
            "MATCH (seed:SEED)-[:SX]->(x:X), (seed)-[:SY]->(y:Y), "
            "(x)-[left:LD]->(common:COMMON), (y)-[right:RD]->(common) "
            "RETURN count(left), count(right);",
            access_mode="r",
        )
    )
    result = list(
        conn.execute(
            "MATCH (x:X)-[edge:L]->(common:COMMON) "
            "RETURN x.id, common.id, edge.score, edge.filteredScore "
            "ORDER BY x.id;",
            access_mode="r",
        )
    )
    indexes = list(conn.execute("CALL show_indexes() RETURN *;"))
    conn.close()
    db.close()
    return (
        result,
        indexes,
        ordinary_result,
    )


def test_parallel_fill_matches_serial_result_and_metadata(tmp_path):
    serial = build_and_fill(tmp_path, "serial", 1)
    parallel = build_and_fill(tmp_path, "parallel", 4)

    expected = [[identifier, 1, FANOUT, FANOUT] for identifier in range(FANOUT)]
    assert serial[0] == parallel[0] == expected
    assert serial[1] == parallel[1]
    duplicate_intersections = (FANOUT + 1) ** 2
    assert (
        serial[2] == parallel[2] == [[duplicate_intersections, duplicate_intersections]]
    )
