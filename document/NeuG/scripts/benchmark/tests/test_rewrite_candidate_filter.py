"""Necessary-condition filters must retain union-label aggregate rewrites."""

import pytest

Database = pytest.importorskip("neug.database").Database


def test_union_and_single_label_candidates_survive_catalog_changes(tmp_path, monkeypatch, capfd):
    monkeypatch.setenv("NEUG_DISABLE_INDEX_REWRITE", "1")
    monkeypatch.delenv("NEUG_INDEX_REWRITE_ALLOW_TARGETS", raising=False)
    db = Database(str(tmp_path / "union"), mode="w", max_thread_num=1)
    conn = db.connect()
    try:
        def run(query):
            return list(conn.execute(query))

        for table in ("A", "B", "C"):
            run(f"CREATE NODE TABLE {table}(id INT64, PRIMARY KEY(id))")
        run("CREATE REL TABLE R(FROM A TO C, FROM B TO C)")
        run("CREATE (:A {id:1}), (:B {id:2}), (:C {id:3}), (:C {id:4})")
        run("MATCH (a:A),(c:C) CREATE (a)-[:R]->(c)")
        run("MATCH (b:B),(c:C {id:3}) CREATE (b)-[:R]->(c)")
        for table in ("A", "B"):
            run(f"ALTER TABLE {table} ADD n INT64 DEFAULT 0")
        queries = [
            ("MATCH (a:A:B)-[:R]->(c:C) RETURN count(*)", [[3]]),
            ("MATCH (a:A)-[:R]->(c:C) RETURN count(*)", [[2]]),
            ("MATCH (a:B:A)-[:R]->(c:C) RETURN count(*)", [[3]]),
        ]
        for query, expected in queries:
            assert run(query) == expected

        def fill(table):
            run(f"FILL {table}(n) FROM (MATCH (a:{table})-[:R]->(c:C) "
                "RETURN a.id, count(*) AS n)")

        fill("A")
        fill("B")
        catalog = run("CALL show_indexes() RETURN *")
        assert len(catalog) == 2
        for iteration in range(2):
            monkeypatch.delenv("NEUG_DISABLE_INDEX_REWRITE", raising=False)
            for number, (query, expected) in enumerate(queries):
                capfd.readouterr()
                assert run(query + f" // round {iteration} query {number}") == expected
                log = capfd.readouterr().err
                assert "Successfully applied" in log
                if number != 1:
                    assert "multi-label index rewrite" in log
            monkeypatch.setenv("NEUG_DISABLE_INDEX_REWRITE", "1")
            for table, index, *_ in run("CALL show_indexes() RETURN *"):
                if table == "B":
                    run(f"CALL drop_index('{table}', '{index}') RETURN *")
            assert len(run("CALL show_indexes() RETURN *")) == 1
            fill("B")
            assert len(run("CALL show_indexes() RETURN *")) == 2
    finally:
        conn.close()
        db.close()
