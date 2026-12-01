"""Q6 preserves parallel KNOWS edges and COUNT's empty-result semantics."""
from collections import Counter
from pathlib import Path

import pytest

Database = pytest.importorskip("neug.database").Database
ROOT = Path(__file__).resolve().parents[4]


@pytest.mark.parametrize("edges", [[], [(1, 2)], [(1, 2), (2, 3)],
                                   [(1, 2), (1, 2), (2, 3)],
                                   [(1, 2), (2, 1), (2, 3)]])
def test_q6_parallel_edges_and_empty_result(tmp_path, monkeypatch, capfd, edges):
    from run_workload import split_cypher_statements

    monkeypatch.setenv("NEUG_DISABLE_INDEX_REWRITE", "1")
    monkeypatch.setenv("NEUG_KEEP_EMPTY_FILL_INDEX", "1")
    monkeypatch.delenv("NEUG_INDEX_REWRITE_ALLOW_TARGETS", raising=False)
    db = Database(str(tmp_path / "q6"), mode="w", max_thread_num=1)
    conn = db.connect()

    def run(text):
        return list(conn.execute(text))

    def setup(text):
        for statement in split_cypher_statements(text):
            run(statement)

    try:
        setup("""
        CREATE NODE TABLE Person(PersonId INT64, PRIMARY KEY(PersonId));
        CREATE NODE TABLE Tag(TagId INT64, PRIMARY KEY(TagId));
        CREATE REL TABLE Person_knows_Person(FROM Person TO Person);
        CREATE REL TABLE Person_hasInterest_Tag(FROM Person TO Tag);
        CREATE (:Person {PersonId:1}), (:Person {PersonId:2}), (:Person {PersonId:3});
        CREATE (:Tag {TagId:1});
        """)
        interests = {1: 2, 2: 0, 3: 3}
        for person, multiplicity in interests.items():
            for _ in range(multiplicity):
                run(f"MATCH (p:Person {{PersonId:{person}}}), (t:Tag) "
                    "CREATE (p)-[:Person_hasInterest_Tag]->(t)")
        neighbors = Counter()
        for source, target in edges:
            run(f"MATCH (a:Person {{PersonId:{source}}}), "
                f"(b:Person {{PersonId:{target}}}) "
                "CREATE (a)-[:Person_knows_Person]->(b)")
            neighbors[source, target] += 1
            neighbors[target, source] += 1
        expected = [[sum(first_count * second_count * interests[end]
                         for (start, middle), first_count in neighbors.items()
                         for (middle2, end), second_count in neighbors.items()
                         if middle == middle2 and start != end)]]
        baseline = (ROOT / "NeuG/queries/baseline/lsqb/q6.cypher").read_text()
        optimized = (ROOT / "NeuG/queries/optimized/lsqb/q6.cypher").read_text()
        assert run(baseline) == expected
        assert run(optimized) == expected
        setup((ROOT / "NeuG/queries/index/lsqb/q6/index.cypher").read_text())
        monkeypatch.delenv("NEUG_DISABLE_INDEX_REWRITE")
        capfd.readouterr()
        assert run(optimized + "\n// rewritten") == expected
        log = capfd.readouterr().err
        if edges:
            assert "Successfully applied index rewrite" in log
            assert "lsqb_q6_neighbor_interest_count" in log
    finally:
        conn.close()
        db.close()
