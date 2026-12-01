"""A shared relationship index must keep Post and Comment keys separate."""
from pathlib import Path

import pytest

Database = pytest.importorskip("neug.database").Database
ROOT = Path(__file__).resolve().parents[4]


def test_fill_selects_the_matching_endpoint_table(tmp_path):
    from run_workload import split_cypher_statements

    db = Database(str(tmp_path / "graph"), mode="w", max_thread_num=1)
    conn = db.connect()

    def execute(script):
        for statement in split_cypher_statements(script):
            list(conn.execute(statement))

    try:
        execute("""
        CREATE NODE TABLE Post(PostId INT64, PRIMARY KEY(PostId));
        CREATE NODE TABLE Comment(CommentId INT64, PRIMARY KEY(CommentId));
        CREATE NODE TABLE Tag(TagId INT64, PRIMARY KEY(TagId));
        CREATE REL TABLE Comment_replyOf_Post(FROM Comment TO Post);
        CREATE REL TABLE Comment_replyOf_Comment(FROM Comment TO Comment);
        CREATE REL TABLE Comment_hasTag_Tag(FROM Comment TO Tag);
        CREATE (:Post {PostId:1}), (:Comment {CommentId:1}),
               (:Comment {CommentId:2}), (:Tag {TagId:1}), (:Tag {TagId:2});
        MATCH (c:Comment {CommentId:1}), (p:Post {PostId:1})
        CREATE (c)-[:Comment_replyOf_Post]->(p);
        MATCH (c:Comment {CommentId:2}), (p:Comment {CommentId:1})
        CREATE (c)-[:Comment_replyOf_Comment]->(p);
        MATCH (c:Comment {CommentId:1}), (t:Tag {TagId:2})
        CREATE (c)-[:Comment_hasTag_Tag]->(t);
        MATCH (c:Comment {CommentId:2}), (t:Tag {TagId:1})
        CREATE (c)-[:Comment_hasTag_Tag]->(t);
        """)
        execute((ROOT / "NeuG/queries/index/lsqb/q5/index.cypher").read_text())
        assert list(conn.execute(
            "MATCH(p:Post)-[r:q5_index]->(t:Tag) "
            "RETURN p.PostId,t.TagId,r.q5_count")) == [[1, 2, 1]]
        assert list(conn.execute(
            "MATCH(c:Comment)-[r:q5_index]->(t:Tag) "
            "RETURN c.CommentId,t.TagId,r.q5_count")) == [[1, 1, 1]]
        assert len(list(conn.execute("CALL show_indexes() RETURN *"))) == 2
    finally:
        conn.close()
        db.close()
