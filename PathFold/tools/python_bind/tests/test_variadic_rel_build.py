#!/usr/bin/env python3

import pytest

from neug.database import Database


FILL_ROOT_POST = """
FILL ROOT_POST() FROM (
    MATCH (post:POST)<-[:REPLYOF*0..]-(message:COMMENT:POST)
    RETURN DISTINCT message.id, post.id
);
"""


def create_reply_graph(tmp_path, name, max_thread_num, edges):
    db_dir = tmp_path / name
    db_dir.mkdir()
    db = Database(db_path=str(db_dir), mode="w", max_thread_num=max_thread_num)
    conn = db.connect()
    conn.execute("CREATE NODE TABLE COMMENT(id INT64, PRIMARY KEY(id));")
    conn.execute("CREATE NODE TABLE POST(id INT64, PRIMARY KEY(id));")
    conn.execute(
        "CREATE REL TABLE REPLYOF(FROM COMMENT TO COMMENT, " "FROM COMMENT TO POST);"
    )
    conn.execute("CREATE REL TABLE ROOT_POST(FROM COMMENT TO POST, FROM POST TO POST);")
    conn.execute("CREATE (:COMMENT {id: 1});")
    conn.execute("CREATE (:COMMENT {id: 2});")
    conn.execute("CREATE (:POST {id: 10});")
    conn.execute("CREATE (:POST {id: 11});")
    for source_label, source_id, destination_label, destination_id in edges:
        conn.execute(
            f"MATCH (src:{source_label} {{id: {source_id}}}), "
            f"(dst:{destination_label} {{id: {destination_id}}}) "
            "CREATE (src)-[:REPLYOF]->(dst);"
        )
    return db, conn


def root_post_rows(conn):
    return list(
        conn.execute(
            "MATCH (message:COMMENT:POST)-[:ROOT_POST]->(post:POST) "
            "RETURN message.id, post.id ORDER BY message.id, post.id;",
            access_mode="r",
        )
    )


@pytest.mark.parametrize("max_thread_num", [1, 4])
def test_variadic_rel_build_matches_root_post_semantics(tmp_path, max_thread_num):
    db, conn = create_reply_graph(
        tmp_path,
        f"root_post_{max_thread_num}",
        max_thread_num,
        [("COMMENT", 1, "COMMENT", 2), ("COMMENT", 2, "POST", 10)],
    )

    fill_result = conn.execute("/* index_step: root_post */\n" + FILL_ROOT_POST)

    assert list(fill_result) == []
    assert root_post_rows(conn) == [[1, 10], [2, 10], [10, 10], [11, 11]]
    conn.close()
    db.close()


def test_variadic_rel_build_supports_bounded_paths(tmp_path):
    db, conn = create_reply_graph(
        tmp_path,
        "root_post_bounded",
        4,
        [("COMMENT", 1, "COMMENT", 2), ("COMMENT", 2, "POST", 10)],
    )

    conn.execute(
        "FILL ROOT_POST() FROM ("
        "MATCH (post:POST)<-[path:REPLYOF*1..2]-(message:COMMENT) "
        "RETURN DISTINCT message.id, post.id);"
    )

    assert root_post_rows(conn) == [[1, 10], [2, 10]]
    conn.close()
    db.close()


@pytest.mark.parametrize(
    ("name", "edges", "error_fragment"),
    [
        (
            "multiple_parents",
            [
                ("COMMENT", 1, "POST", 10),
                ("COMMENT", 1, "POST", 11),
            ],
            "multiple parents",
        ),
        (
            "cycle",
            [
                ("COMMENT", 1, "COMMENT", 2),
                ("COMMENT", 2, "COMMENT", 1),
            ],
            "cycle detected",
        ),
    ],
)
def test_variadic_rel_build_rejects_non_tree_input_without_partial_edges(
    tmp_path, name, edges, error_fragment
):
    db, conn = create_reply_graph(tmp_path, name, 4, edges)

    with pytest.raises(RuntimeError, match=error_fragment):
        conn.execute(FILL_ROOT_POST)

    assert root_post_rows(conn) == []
    assert list(conn.execute("CALL show_indexes() RETURN *;")) == []
    conn.close()
    db.close()


def test_non_recursive_relation_fill_uses_regular_rel_index(tmp_path):
    db_dir = tmp_path / "generic_relation_fill"
    db_dir.mkdir()
    db = Database(db_path=str(db_dir), mode="w", max_thread_num=4)
    conn = db.connect()
    conn.execute("CREATE NODE TABLE PERSON(id INT64, PRIMARY KEY(id));")
    conn.execute("CREATE REL TABLE KNOWS(FROM PERSON TO PERSON);")
    conn.execute("CREATE REL TABLE KNOWS_COPY(FROM PERSON TO PERSON);")
    conn.execute("CREATE (:PERSON {id: 1});")
    conn.execute("CREATE (:PERSON {id: 2});")
    conn.execute(
        "MATCH (a:PERSON {id: 1}), (b:PERSON {id: 2}) " "CREATE (a)-[:KNOWS]->(b);"
    )

    conn.execute(
        "FILL KNOWS_COPY() FROM ("
        "MATCH (a:PERSON)-[:KNOWS]->(b:PERSON) RETURN a.id, b.id);"
    )

    assert list(
        conn.execute(
            "MATCH (a:PERSON)-[:KNOWS_COPY]->(b:PERSON) " "RETURN a.id, b.id;",
            access_mode="r",
        )
    ) == [[1, 2]]
    indexes = list(conn.execute("CALL show_indexes() RETURN *;"))
    assert len(indexes) == 1
    assert indexes[0][0] == "KNOWS_COPY"
    assert indexes[0][2] == "FILL"
    assert "variableLength" not in indexes[0][1]
    conn.close()
    db.close()


def test_empty_relation_fill_skips_rewrite_index_and_can_be_rebuilt(tmp_path):
    db_dir = tmp_path / "empty_relation_fill"
    db_dir.mkdir()
    db = Database(db_path=str(db_dir), mode="w", max_thread_num=4)
    conn = db.connect()
    try:
        conn.execute("CREATE NODE TABLE PERSON(id INT64, PRIMARY KEY(id));")
        conn.execute("CREATE REL TABLE KNOWS(FROM PERSON TO PERSON);")
        conn.execute("CREATE REL TABLE KNOWS_COPY(FROM PERSON TO PERSON);")
        conn.execute("CREATE (:PERSON {id: 1});")
        conn.execute("CREATE (:PERSON {id: 2});")

        fill_query = (
            "FILL KNOWS_COPY() FROM ("
            "MATCH (a:PERSON)-[:KNOWS]->(b:PERSON) RETURN a.id, b.id);"
        )
        conn.execute(fill_query)

        assert list(
            conn.execute(
                "MATCH (a:PERSON)-[:KNOWS_COPY]->(b:PERSON) "
                "RETURN a.id, b.id;",
                access_mode="r",
            )
        ) == []
        assert list(conn.execute("CALL show_indexes() RETURN *;")) == []

        conn.execute(
            "MATCH (a:PERSON {id: 1}), (b:PERSON {id: 2}) "
            "CREATE (a)-[:KNOWS]->(b);"
        )
        conn.execute(fill_query)

        assert list(
            conn.execute(
                "MATCH (a:PERSON)-[:KNOWS_COPY]->(b:PERSON) "
                "RETURN a.id, b.id;",
                access_mode="r",
            )
        ) == [[1, 2]]
        indexes = list(conn.execute("CALL show_indexes() RETURN *;"))
        assert len(indexes) == 1
        assert indexes[0][0] == "KNOWS_COPY"
        assert indexes[0][2] == "FILL"
    finally:
        conn.close()
        db.close()


def test_empty_relation_fill_can_be_retained_explicitly(tmp_path, monkeypatch):
    monkeypatch.setenv("NEUG_KEEP_EMPTY_FILL_INDEX", "1")
    db_dir = tmp_path / "retained_empty_relation_fill"
    db_dir.mkdir()
    db = Database(db_path=str(db_dir), mode="w", max_thread_num=4)
    conn = db.connect()
    try:
        conn.execute("CREATE NODE TABLE PERSON(id INT64, PRIMARY KEY(id));")
        conn.execute("CREATE REL TABLE KNOWS(FROM PERSON TO PERSON);")
        conn.execute("CREATE REL TABLE KNOWS_COPY(FROM PERSON TO PERSON);")
        conn.execute("CREATE (:PERSON {id: 1});")
        conn.execute("CREATE (:PERSON {id: 2});")

        conn.execute(
            "FILL KNOWS_COPY() FROM ("
            "MATCH (a:PERSON)-[:KNOWS]->(b:PERSON) RETURN a.id, b.id);"
        )

        indexes = list(conn.execute("CALL show_indexes() RETURN *;"))
        assert len(indexes) == 1
        assert indexes[0][0] == "KNOWS_COPY"
        assert indexes[0][2] == "FILL"
    finally:
        conn.close()
