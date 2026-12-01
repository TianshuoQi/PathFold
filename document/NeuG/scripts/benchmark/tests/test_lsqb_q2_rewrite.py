"""REL FILL aggregates must retain the relationship that supplies properties."""
from pathlib import Path

import pytest

Database = pytest.importorskip("neug.database").Database
ROOT = Path(__file__).resolve().parents[4]


CASES = [("paired", counts, knows)
         for counts in [(2, 3), (2, 0), (0, 3), (0, 0)]
         for knows in [(1, 0), (0, 1), (2, 0), (1, 1), (0, 0)]]
CASES += [(variant, (2, 3), (2, 0)) for variant in
          ["legacy_paired", "self_loop", "missing_reverse", "same_direction", "filtered_reverse", "mixed_distinct"]]


@pytest.mark.parametrize("index_variant,counts,knows_counts", CASES)
def test_q2_preserves_target_scan(tmp_path, monkeypatch, capfd, index_variant, counts, knows_counts):
    from run_workload import split_cypher_statements

    monkeypatch.setenv("NEUG_DISABLE_INDEX_REWRITE", "1")
    monkeypatch.setenv("NEUG_KEEP_EMPTY_FILL_INDEX", "1")
    monkeypatch.delenv("NEUG_INDEX_REWRITE_ALLOW_TARGETS", raising=False)
    db = Database(str(tmp_path / "q2"), mode="w", max_thread_num=1)
    conn = db.connect()

    def run(query):
        return list(conn.execute(query))

    def setup(script):
        for statement in split_cypher_statements(script):
            run(statement)

    try:
        setup("""
        CREATE NODE TABLE Person(PersonId INT64, PRIMARY KEY(PersonId));
        CREATE NODE TABLE Comment(CommentId INT64, PRIMARY KEY(CommentId));
        CREATE NODE TABLE Post(PostId INT64, PRIMARY KEY(PostId));
        CREATE REL TABLE Person_knows_Person(FROM Person TO Person);
        CREATE REL TABLE Comment_hasCreator_Person(FROM Comment TO Person);
        CREATE REL TABLE Comment_replyOf_Post(FROM Comment TO Post);
        CREATE REL TABLE Post_hasCreator_Person(FROM Post TO Person);
        CREATE (:Person {PersonId:1}), (:Person {PersonId:2}),
               (:Post {PostId:1}), (:Post {PostId:2});
        MATCH (p:Post {PostId:1}), (a:Person {PersonId:1})
        CREATE (p)-[:Post_hasCreator_Person]->(a);
        MATCH (p:Post {PostId:2}), (a:Person {PersonId:2})
        CREATE (p)-[:Post_hasCreator_Person]->(a);
        """)
        for (src, dst), multiplicity in zip(((1, 2), (2, 1)), knows_counts):
            for _ in range(multiplicity):
                run(f"MATCH (a:Person {{PersonId:{src}}}), (b:Person {{PersonId:{dst}}}) "
                    "CREATE (a)-[:Person_knows_Person]->(b)")
        for owner, count in enumerate(counts, 1):
            for ordinal in range(count):
                run(f"MATCH (a:Person {{PersonId:{owner}}}), (p:Post {{PostId:{3-owner}}}) "
                    f"CREATE (a)<-[:Comment_hasCreator_Person]-(c:Comment {{CommentId:{owner*10+ordinal}}})"
                    "-[:Comment_replyOf_Post]->(p)")
        if index_variant == "self_loop":
            run("MATCH (p:Person {PersonId:1}) CREATE (p)-[:Person_knows_Person]->(p)")
            run("MATCH (a:Person {PersonId:1}), (p:Post {PostId:1}) "
                "CREATE (a)<-[:Comment_hasCreator_Person]-(c:Comment {CommentId:99})"
                "-[:Comment_replyOf_Post]->(p)")
        queries = [(ROOT / f"NeuG/queries/{area}/lsqb/q2.cypher").read_text()
                   for area in ("baseline", "optimized")]
        expected = [[sum(counts) * sum(knows_counts) + (2 if index_variant == "self_loop" else 0)]]
        assert all(run(query) == expected for query in queries)
        index = (ROOT / "NeuG/queries/index/lsqb/q2/index.cypher").read_text()
        if index_variant == "missing_reverse":
            index = index[:index.index("FILL Person_knows_Person(q2_cnt_rev)")]
        elif index_variant == "same_direction":
            first, second = index.split("FILL Person_knows_Person(q2_cnt_rev)", 1)
            second = second.replace("MATCH (person2)", "MATCH (person1)").replace(
                "->(person1)", "->(person2)")
            index = first + "FILL Person_knows_Person(q2_cnt_rev)" + second
        elif index_variant == "filtered_reverse":
            index = index.replace("->(person1)\n", "->(person1)\n  WHERE comment.CommentId < 20\n")
        elif index_variant == "mixed_distinct":
            first, second = index.split("FILL Person_knows_Person(q2_cnt_rev)", 1)
            index = first + "FILL Person_knows_Person(q2_cnt_rev)" + second.replace("WITH DISTINCT", "WITH")
        elif index_variant == "legacy_paired":
            index = index.replace("WITH DISTINCT", "WITH")
        setup(index)
        expected_properties = ([[1, 2, counts[0], counts[1]]] * knows_counts[0]
                               + [[2, 1, counts[1], counts[0]]] * knows_counts[1])
        if index_variant == "self_loop":
            expected_properties.append([1, 1, 1, 1])
        if index_variant in {"paired", "self_loop"}:
            assert sorted(run("MATCH (a:Person)-[k:Person_knows_Person]->(b:Person) "
                              "RETURN a.PersonId,b.PersonId,k.q2_cnt_fwd,k.q2_cnt_rev")) == sorted(expected_properties)
        monkeypatch.delenv("NEUG_DISABLE_INDEX_REWRITE")
        for query in queries:
            capfd.readouterr()
            assert run(query + "\n// rewritten") == expected
            log = capfd.readouterr().err
            if index_variant in {"paired", "legacy_paired", "self_loop"}:
                assert "Successfully applied index rewrite: directional pair count indexes" in log
            else:
                assert "directional pair count indexes" not in log
    finally:
        conn.close()
        db.close()
