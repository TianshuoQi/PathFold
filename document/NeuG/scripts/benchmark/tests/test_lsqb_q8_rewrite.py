"""Q8 rewrites to full ordered Tag-pair counts, including empty matches."""
from pathlib import Path

import pytest

Database = pytest.importorskip("neug.database").Database
ROOT = Path(__file__).resolve().parents[4]


@pytest.mark.parametrize("with_paths", [False, True])
@pytest.mark.parametrize("query_kind", ["baseline", "optimized"])
def test_q8_anti_edge_preserves_tag_multiplicity(tmp_path, monkeypatch, capfd, with_paths, query_kind):
    from run_workload import split_cypher_statements

    monkeypatch.setenv("NEUG_DISABLE_INDEX_REWRITE", "1")
    monkeypatch.setenv("NEUG_KEEP_EMPTY_FILL_INDEX", "1")
    monkeypatch.delenv("NEUG_INDEX_REWRITE_ALLOW_TARGETS", raising=False)
    db = Database(str(tmp_path / "q8"), mode="w", max_thread_num=1)
    conn = db.connect()

    def run(query):
        return list(conn.execute(query))

    def setup(script):
        for statement in split_cypher_statements(script):
            run(statement)

    try:
        setup("""
        CREATE NODE TABLE Post(PostId INT64, PRIMARY KEY(PostId));
        CREATE NODE TABLE Comment(CommentId INT64, PRIMARY KEY(CommentId));
        CREATE NODE TABLE Tag(TagId INT64, PRIMARY KEY(TagId));
        CREATE REL TABLE Post_hasTag_Tag(FROM Post TO Tag);
        CREATE REL TABLE Comment_hasTag_Tag(FROM Comment TO Tag);
        CREATE REL TABLE Comment_replyOf_Post(FROM Comment TO Post);
        CREATE REL TABLE Comment_replyOf_Comment(FROM Comment TO Comment);
        CREATE (:Post {PostId:1}), (:Post {PostId:2}),
               (:Comment {CommentId:1}), (:Comment {CommentId:2}),
               (:Comment {CommentId:3}), (:Tag {TagId:1}), (:Tag {TagId:2});
        """)
        if with_paths:
            setup("""
            MATCH (p:Post), (t:Tag {TagId:1}) CREATE (p)-[:Post_hasTag_Tag]->(t);
            MATCH (c:Comment {CommentId:1}), (p:Post {PostId:1})
            CREATE (c)-[:Comment_replyOf_Post]->(p);
            MATCH (c:Comment {CommentId:2}), (p:Post {PostId:2})
            CREATE (c)-[:Comment_replyOf_Post]->(p);
            MATCH (c:Comment {CommentId:1}), (t:Tag {TagId:2})
            CREATE (c)-[:Comment_hasTag_Tag]->(t), (c)-[:Comment_hasTag_Tag]->(t);
            MATCH (c:Comment {CommentId:2}), (t:Tag) CREATE (c)-[:Comment_hasTag_Tag]->(t);
            MATCH (c:Comment {CommentId:3}), (m:Comment {CommentId:1}), (t:Tag {TagId:1})
            CREATE (c)-[:Comment_replyOf_Comment]->(m), (c)-[:Comment_hasTag_Tag]->(t);
            """)
        original = (ROOT / "NeuG/queries/baseline/lsqb/q8.cypher").read_text()
        candidate = (ROOT / f"NeuG/queries/{query_kind}/lsqb/q8.cypher").read_text()
        expected = run(original)
        assert expected == [[4 if with_paths else 0]]
        assert run(candidate) == expected
        setup((ROOT / "NeuG/queries/index/lsqb/q8/index.cypher").read_text())
        pairs = sorted(run("MATCH (a:Tag)-[r:q8_tag_pair_index]->(b:Tag) "
                           "RETURN a.TagId, b.TagId, r.pathCount"))
        assert pairs == ([[1, 2, 2], [2, 1, 2]] if with_paths else [])
        monkeypatch.delenv("NEUG_DISABLE_INDEX_REWRITE")
        capfd.readouterr()
        assert run(candidate + "\n// rewritten") == expected
        log = capfd.readouterr().err
        assert "Successfully applied index rewrite" in log
        assert "q8_tag_pair_index_pathCount" in log
    finally:
        conn.close()
        db.close()
