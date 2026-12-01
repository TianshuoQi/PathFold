#!/usr/bin/env python3

import re

from neug.database import Database


def test_longer_fill_pattern_wins_when_shorter_index_was_created_first(tmp_path, capfd):
    db_dir = tmp_path / "longest_fill_pattern_first"
    db_dir.mkdir()
    db = Database(db_path=str(db_dir), mode="w", max_thread_num=1)
    conn = db.connect()
    try:
        for label in ("C", "X", "Y", "Z"):
            conn.execute(f"CREATE NODE TABLE {label}(id INT64, PRIMARY KEY(id));")
        conn.execute("CREATE REL TABLE R1(FROM C TO X);")
        conn.execute("CREATE REL TABLE R2(FROM X TO Y);")
        conn.execute("CREATE REL TABLE R3(FROM Y TO Z);")

        conn.execute("CREATE (:C {id: 1}), (:C {id: 2});")
        conn.execute("CREATE (:X {id: 1});")
        conn.execute("CREATE (:Y {id: 1});")
        conn.execute("CREATE (:Z {id: 1}), (:Z {id: 2});")
        conn.execute("MATCH (c:C), (x:X) CREATE (c)-[:R1]->(x);")
        conn.execute("MATCH (x:X), (y:Y) CREATE (x)-[:R2]->(y);")
        conn.execute("MATCH (y:Y), (z:Z) CREATE (y)-[:R3]->(z);")

        query = (
            "MATCH (c:C)-[:R1]->(x:X)-[:R2]->(y:Y)-[:R3]->(z:Z) "
            "RETURN count(*);"
        )
        assert list(conn.execute(query)) == [[4]]

        # Create the shorter suffix first so registration order favors it.
        conn.execute("ALTER TABLE Z ADD short_count INT64 DEFAULT 0;")
        conn.execute(
            "FILL Z(short_count) FROM ("
            "MATCH (y:Y)-[:R3]->(z:Z) RETURN z.id, count(*) AS short_count);"
        )

        conn.execute("ALTER TABLE Y ADD long_count INT64 DEFAULT 0;")
        conn.execute(
            "FILL Y(long_count) FROM ("
            "MATCH (c:C)-[:R1]->(x:X)-[:R2]->(y:Y) "
            "RETURN y.id, count(*) AS long_count);"
        )

        # B must be applied first, and A must not subsequently multiply the
        # already aggregated contribution even though A's suffix still matches.
        capfd.readouterr()
        assert list(conn.execute(query)) == [[4]]
        applied = re.findall(r"Successfully applied [^:\n]*index[^:\n]*: (\S+)",
                             capfd.readouterr().err)
        assert applied and all(name.startswith("fill_Y_long_count_") for name in applied)
    finally:
        conn.close()
        db.close()
