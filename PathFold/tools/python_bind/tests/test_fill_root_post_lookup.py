#!/usr/bin/env python3

import pytest

from neug.database import Database


def create_database(tmp_path, name, max_thread_num=4):
    db_dir = tmp_path / name
    db_dir.mkdir()
    db = Database(db_path=str(db_dir), mode="w", max_thread_num=max_thread_num)
    return db, db.connect()


def create_node(conn, label, identifier):
    conn.execute(f"CREATE (n:{label} {{id: {identifier}}});")


def create_edge(conn, src_label, src_id, edge_label, dst_label, dst_id):
    conn.execute(
        f"MATCH (src:{src_label} {{id: {src_id}}}), "
        f"(dst:{dst_label} {{id: {dst_id}}}) "
        f"CREATE (src)-[:{edge_label}]->(dst);"
    )


@pytest.mark.parametrize("max_thread_num", [1, 4])
def test_bi15_shape_uses_fill_root_lookup_and_preserves_weight(
    tmp_path, max_thread_num
):
    db, conn = create_database(tmp_path, f"bi15_{max_thread_num}", max_thread_num)
    conn.execute("CREATE NODE TABLE PERSON(id INT64, PRIMARY KEY(id));")
    conn.execute("CREATE NODE TABLE COMMENT(id INT64, PRIMARY KEY(id));")
    conn.execute("CREATE NODE TABLE POST(id INT64, PRIMARY KEY(id));")
    conn.execute("CREATE NODE TABLE FORUM(id INT64, PRIMARY KEY(id));")
    conn.execute("CREATE REL TABLE KNOWS(FROM PERSON TO PERSON);")
    conn.execute(
        "CREATE REL TABLE HASCREATOR(FROM COMMENT TO PERSON, FROM POST TO PERSON);"
    )
    conn.execute(
        "CREATE REL TABLE REPLYOF(FROM COMMENT TO COMMENT, FROM COMMENT TO POST);"
    )
    conn.execute("CREATE REL TABLE CONTAINEROF(FROM FORUM TO POST);")
    for label, identifier in [
        ("PERSON", 1),
        ("PERSON", 2),
        ("COMMENT", 101),
        ("COMMENT", 102),
        ("POST", 10),
        ("FORUM", 20),
    ]:
        create_node(conn, label, identifier)
    create_edge(conn, "PERSON", 1, "KNOWS", "PERSON", 2)
    create_edge(conn, "COMMENT", 101, "HASCREATOR", "PERSON", 1)
    create_edge(conn, "COMMENT", 102, "HASCREATOR", "PERSON", 2)
    create_edge(conn, "COMMENT", 102, "REPLYOF", "COMMENT", 101)
    create_edge(conn, "COMMENT", 101, "REPLYOF", "POST", 10)
    create_edge(conn, "FORUM", 20, "CONTAINEROF", "POST", 10)
    conn.execute("ALTER TABLE KNOWS ADD IF NOT EXISTS bi15_weight DOUBLE DEFAULT 1.0;")

    conn.execute(
        "FILL KNOWS(bi15_weight) FROM ("
        "MATCH (pA:PERSON)-[:KNOWS]->(pB:PERSON) WITH pA, pB "
        "MATCH (pA)<-[:HASCREATOR]-(m1:COMMENT:POST)-[:REPLYOF]-"
        "(m2:COMMENT:POST)-[:HASCREATOR]->(pB), "
        "(m1)-[:REPLYOF*0..]->(p:POST)<-[:CONTAINEROF]-(:FORUM) "
        "WITH pA, pB, sum(CASE (label(m1) = 'POST' OR label(m2) = 'POST') "
        "WHEN TRUE THEN 1.0 ELSE 0.5 END) AS w "
        "RETURN pA.id, pB.id, 1.0 / (w + 1.0));"
    )

    rows = list(
        conn.execute(
            "MATCH (a:PERSON)-[e:KNOWS]->(b:PERSON) "
            "RETURN a.id, b.id, e.bi15_weight;",
            access_mode="r",
        )
    )
    assert rows[0][0:2] == [1, 2]
    assert rows[0][2] == pytest.approx(2.0 / 3.0)
    conn.close()
    db.close()


@pytest.mark.parametrize("max_thread_num", [1, 4])
def test_fused_bi_reply_counts_preserve_forward_reverse_and_post_subsets(
    tmp_path, max_thread_num
):
    db, conn = create_database(
        tmp_path, f"bi_reply_counts_{max_thread_num}", max_thread_num
    )
    conn.execute("CREATE NODE TABLE PERSON(id INT64, PRIMARY KEY(id));")
    conn.execute("CREATE NODE TABLE COMMENT(id INT64, PRIMARY KEY(id));")
    conn.execute("CREATE NODE TABLE POST(id INT64, PRIMARY KEY(id));")
    conn.execute("CREATE REL TABLE KNOWS(FROM PERSON TO PERSON);")
    conn.execute(
        "CREATE REL TABLE HASCREATOR(FROM COMMENT TO PERSON, FROM POST TO PERSON);"
    )
    conn.execute(
        "CREATE REL TABLE REPLYOF(FROM COMMENT TO COMMENT, FROM COMMENT TO POST);"
    )
    for label, identifier in [
        ("PERSON", 1),
        ("PERSON", 2),
        ("COMMENT", 101),
        ("COMMENT", 102),
        ("COMMENT", 103),
        ("COMMENT", 104),
        ("COMMENT", 201),
        ("COMMENT", 202),
        ("POST", 301),
        ("POST", 302),
    ]:
        create_node(conn, label, identifier)
    create_edge(conn, "PERSON", 1, "KNOWS", "PERSON", 2)
    for message in (101, 102):
        create_edge(conn, "COMMENT", message, "HASCREATOR", "PERSON", 1)
    for message in (103, 104):
        create_edge(conn, "COMMENT", message, "HASCREATOR", "PERSON", 2)
    create_edge(conn, "COMMENT", 201, "HASCREATOR", "PERSON", 2)
    create_edge(conn, "COMMENT", 202, "HASCREATOR", "PERSON", 1)
    create_edge(conn, "POST", 301, "HASCREATOR", "PERSON", 2)
    create_edge(conn, "POST", 302, "HASCREATOR", "PERSON", 1)
    create_edge(conn, "COMMENT", 101, "REPLYOF", "POST", 301)
    create_edge(conn, "COMMENT", 102, "REPLYOF", "COMMENT", 201)
    create_edge(conn, "COMMENT", 103, "REPLYOF", "POST", 302)
    create_edge(conn, "COMMENT", 104, "REPLYOF", "COMMENT", 202)
    for prop in (
        "bi14_case1_fwd",
        "bi14_case1_rev",
        "bi15_post_fwd",
        "bi15_post_rev",
    ):
        conn.execute(
            f"ALTER TABLE KNOWS ADD IF NOT EXISTS {prop} INT64 DEFAULT 0;"
        )

    conn.execute(
        "FILL KNOWS(bi14_case1_fwd, bi15_post_fwd) FROM ("
        "MATCH (pA:PERSON)-[:KNOWS]->(pB:PERSON) WITH pA, pB "
        "MATCH (pA)<-[:HASCREATOR]-(comment:COMMENT)-[:REPLYOF]->"
        "(target:COMMENT:POST)-[:HASCREATOR]->(pB) "
        "RETURN pA.id, pB.id, count(comment), "
        "sum(CASE label(target) = 'POST' WHEN TRUE THEN 1 ELSE 0 END));"
    )
    conn.execute(
        "FILL KNOWS(bi14_case1_rev, bi15_post_rev) FROM ("
        "MATCH (pA:PERSON)-[:KNOWS]->(pB:PERSON) WITH pA, pB "
        "MATCH (pB)<-[:HASCREATOR]-(comment:COMMENT)-[:REPLYOF]->"
        "(target:COMMENT:POST)-[:HASCREATOR]->(pA) "
        "RETURN pA.id, pB.id, count(comment), "
        "sum(CASE label(target) = 'POST' WHEN TRUE THEN 1 ELSE 0 END));"
    )

    assert list(
        conn.execute(
            "MATCH (:PERSON {id: 1})-[knows:KNOWS]->(:PERSON {id: 2}) "
            "RETURN knows.bi14_case1_fwd, knows.bi14_case1_rev, "
            "knows.bi15_post_fwd, knows.bi15_post_rev;",
            access_mode="r",
        )
    ) == [[2, 2, 1, 1]]
    conn.close()
    db.close()


@pytest.mark.parametrize("max_thread_num", [1, 4])
def test_bi4_shape_uses_fill_root_lookup_and_preserves_count(tmp_path, max_thread_num):
    db, conn = create_database(tmp_path, f"bi4_{max_thread_num}", max_thread_num)
    conn.execute("CREATE NODE TABLE PERSON(id INT64, PRIMARY KEY(id));")
    conn.execute("CREATE NODE TABLE COMMENT(id INT64, PRIMARY KEY(id));")
    conn.execute("CREATE NODE TABLE POST(id INT64, PRIMARY KEY(id));")
    conn.execute("CREATE NODE TABLE FORUM(id INT64, PRIMARY KEY(id));")
    conn.execute("CREATE REL TABLE HASMEMBER(FROM FORUM TO PERSON);")
    conn.execute(
        "CREATE REL TABLE HASCREATOR(FROM COMMENT TO PERSON, FROM POST TO PERSON);"
    )
    conn.execute(
        "CREATE REL TABLE REPLYOF(FROM COMMENT TO COMMENT, FROM COMMENT TO POST);"
    )
    conn.execute("CREATE REL TABLE CONTAINEROF(FROM FORUM TO POST);")
    for label, identifier in [
        ("PERSON", 1),
        ("COMMENT", 101),
        ("POST", 10),
        ("FORUM", 20),
    ]:
        create_node(conn, label, identifier)
    create_edge(conn, "FORUM", 20, "HASMEMBER", "PERSON", 1)
    create_edge(conn, "COMMENT", 101, "HASCREATOR", "PERSON", 1)
    create_edge(conn, "COMMENT", 101, "REPLYOF", "POST", 10)
    create_edge(conn, "FORUM", 20, "CONTAINEROF", "POST", 10)
    conn.execute(
        "ALTER TABLE HASMEMBER ADD IF NOT EXISTS messageCount INT64 DEFAULT 0;"
    )

    conn.execute(
        "FILL HASMEMBER(messageCount) FROM ("
        "MATCH (forum:FORUM)-[:HASMEMBER]->(person:PERSON), "
        "(forum)-[:CONTAINEROF]->(post:POST)<-[:REPLYOF*0..]-"
        "(message:COMMENT:POST)-[:HASCREATOR]->(person) "
        "RETURN forum.id, person.id, count(DISTINCT message));"
    )

    assert list(
        conn.execute(
            "MATCH (f:FORUM)-[e:HASMEMBER]->(p:PERSON) "
            "RETURN f.id, p.id, e.messageCount;",
            access_mode="r",
        )
    ) == [[20, 1, 1]]
    conn.close()
    db.close()


@pytest.mark.parametrize("max_thread_num", [1, 4])
def test_bi12_shape_uses_fill_root_lookup_with_endpoint_predicate(
    tmp_path, max_thread_num
):
    db, conn = create_database(tmp_path, f"bi12_{max_thread_num}", max_thread_num)
    conn.execute("CREATE NODE TABLE PERSON(id INT64, PRIMARY KEY(id));")
    conn.execute(
        "CREATE NODE TABLE COMMENT("
        "id INT64, content STRING, length INT64, creationDate INT64, "
        "PRIMARY KEY(id));"
    )
    conn.execute(
        "CREATE NODE TABLE POST("
        "id INT64, content STRING, length INT64, creationDate INT64, "
        "language STRING, PRIMARY KEY(id));"
    )
    conn.execute(
        "CREATE REL TABLE HASCREATOR(FROM COMMENT TO PERSON, FROM POST TO PERSON);"
    )
    conn.execute(
        "CREATE REL TABLE REPLYOF(FROM COMMENT TO COMMENT, FROM COMMENT TO POST);"
    )
    conn.execute("CREATE (:PERSON {id: 1});")
    conn.execute("CREATE (:PERSON {id: 2});")
    conn.execute(
        "CREATE (:POST {id: 10, content: 'post-uz', length: 10, "
        "creationDate: 200, language: 'uz'});"
    )
    conn.execute(
        "CREATE (:POST {id: 11, content: 'post-en', length: 10, "
        "creationDate: 200, language: 'en'});"
    )
    conn.execute(
        "CREATE (:POST {id: 12, content: 'post-null', length: 10, "
        "creationDate: 200});"
    )
    for comment_id, content, length, creation_date in [
        (101, "first", 10, 200),
        (102, "second", 10, 200),
        (103, "wrong-root", 10, 200),
        (104, "too-long", 300, 200),
        (105, None, 10, 200),
        (106, "too-old", 10, 50),
    ]:
        properties = (
            f"id: {comment_id}, length: {length}, creationDate: {creation_date}"
        )
        if content is not None:
            properties += f", content: '{content}'"
        conn.execute(f"CREATE (:COMMENT {{{properties}}});")

    for post_id, person_id in [(10, 1), (11, 2), (12, 2)]:
        create_edge(conn, "POST", post_id, "HASCREATOR", "PERSON", person_id)
    for comment_id, person_id in [
        (101, 1),
        (102, 1),
        (103, 2),
        (104, 2),
        (105, 2),
        (106, 2),
    ]:
        create_edge(conn, "COMMENT", comment_id, "HASCREATOR", "PERSON", person_id)
    for comment_id, post_id in [
        (101, 10),
        (102, 10),
        (103, 11),
        (104, 10),
        (105, 10),
        (106, 10),
    ]:
        create_edge(conn, "COMMENT", comment_id, "REPLYOF", "POST", post_id)

    conn.execute(
        "ALTER TABLE PERSON ADD IF NOT EXISTS bi12MessageCount INT64 DEFAULT 0;"
    )
    conn.execute(
        "FILL PERSON(bi12MessageCount) FROM ("
        "MATCH (person:PERSON)<-[:HASCREATOR]-(message:COMMENT:POST)"
        "-[:REPLYOF*0..]->(post:POST) "
        "WHERE message.content IS NOT NULL "
        "AND message.length < 200 "
        "AND message.creationDate > 100 "
        "AND post.language IN ['uz'] "
        "RETURN person.id, count(message));"
    )

    assert list(
        conn.execute(
            "MATCH (person:PERSON) "
            "RETURN person.id, person.bi12MessageCount ORDER BY person.id;",
            access_mode="r",
        )
    ) == [[1, 3], [2, 1]]
    conn.close()
    db.close()


def create_fallback_graph(tmp_path, name, edges):
    db, conn = create_database(tmp_path, name)
    conn.execute("CREATE NODE TABLE PERSON(id INT64, PRIMARY KEY(id));")
    conn.execute("CREATE NODE TABLE COMMENT(id INT64, PRIMARY KEY(id));")
    conn.execute("CREATE NODE TABLE POST(id INT64, PRIMARY KEY(id));")
    conn.execute("CREATE NODE TABLE FORUM(id INT64, PRIMARY KEY(id));")
    conn.execute("CREATE REL TABLE KNOWS(FROM PERSON TO PERSON);")
    conn.execute(
        "CREATE REL TABLE HASCREATOR(FROM COMMENT TO PERSON, FROM POST TO PERSON);"
    )
    conn.execute(
        "CREATE REL TABLE REPLYOF(FROM COMMENT TO COMMENT, FROM COMMENT TO POST);"
    )
    conn.execute("CREATE REL TABLE CONTAINEROF(FROM FORUM TO POST);")
    conn.execute("CREATE (:PERSON {id: 20});")
    conn.execute("CREATE (:PERSON {id: 21});")
    conn.execute("CREATE (:COMMENT {id: 1});")
    conn.execute("CREATE (:COMMENT {id: 2});")
    conn.execute("CREATE (:COMMENT {id: 3});")
    conn.execute("CREATE (:POST {id: 10});")
    conn.execute("CREATE (:POST {id: 11});")
    conn.execute("CREATE (:POST {id: 12});")
    conn.execute("CREATE (:FORUM {id: 30});")
    create_edge(conn, "PERSON", 20, "KNOWS", "PERSON", 21)
    create_edge(conn, "COMMENT", 1, "HASCREATOR", "PERSON", 20)
    create_edge(conn, "COMMENT", 2, "HASCREATOR", "PERSON", 21)
    create_edge(conn, "POST", 12, "HASCREATOR", "PERSON", 20)
    create_edge(conn, "COMMENT", 3, "HASCREATOR", "PERSON", 21)
    for post_id in [10, 11, 12]:
        create_edge(conn, "FORUM", 30, "CONTAINEROF", "POST", post_id)
    for edge in edges:
        create_edge(conn, *edge)
    conn.execute("ALTER TABLE KNOWS ADD IF NOT EXISTS pathCount INT64 DEFAULT 0;")
    return db, conn


FILL_PATH_COUNT = (
    "FILL KNOWS(pathCount) FROM ("
    "MATCH (a:PERSON)-[:KNOWS]->(b:PERSON) WITH a, b "
    "MATCH (a)<-[:HASCREATOR]-(m1:COMMENT:POST)-[:REPLYOF]-"
    "(m2:COMMENT:POST)-[:HASCREATOR]->(b) WITH a, b, m1, m2 "
    "MATCH (m1)-[:REPLYOF*0..3]->(post:POST)<-[:CONTAINEROF]-(:FORUM) "
    "WITH a, b, sum(CASE (label(m1) = 'POST' OR label(m2) = 'POST') "
    "WHEN TRUE THEN 1 ELSE 1 END) AS pathCount "
    "RETURN a.id, b.id, pathCount);"
)

FILL_PATH_COUNT_WITH_POST_PREDICATE = (
    "FILL KNOWS(pathCount) FROM ("
    "MATCH (a:PERSON)-[:KNOWS]->(b:PERSON) WITH a, b "
    "MATCH (a)<-[:HASCREATOR]-(m1:COMMENT:POST)-[:REPLYOF]-"
    "(m2:COMMENT:POST)-[:HASCREATOR]->(b) WITH a, b, m1, m2 "
    "MATCH (m1)-[:REPLYOF*0..3]->(post:POST)<-[:CONTAINEROF]-(:FORUM) "
    "WHERE post.id IN [10, 12] "
    "WITH a, b, sum(CASE (label(m1) = 'POST' OR label(m2) = 'POST') "
    "WHEN TRUE THEN 1 ELSE 1 END) AS pathCount "
    "RETURN a.id, b.id, pathCount);"
)


@pytest.mark.parametrize(
    ("name", "edges", "expected_count", "warning_reason"),
    [
        (
            "multiple_parents",
            [
                ("COMMENT", 2, "REPLYOF", "COMMENT", 1),
                ("COMMENT", 1, "REPLYOF", "POST", 10),
                ("COMMENT", 1, "REPLYOF", "POST", 11),
                ("COMMENT", 3, "REPLYOF", "POST", 12),
            ],
            3,
            "multiple parents",
        ),
        (
            "duplicate_parent_edge",
            [
                ("COMMENT", 2, "REPLYOF", "COMMENT", 1),
                ("COMMENT", 1, "REPLYOF", "POST", 10),
                ("COMMENT", 1, "REPLYOF", "POST", 10),
                ("COMMENT", 3, "REPLYOF", "POST", 12),
            ],
            3,
            "multiple parents",
        ),
        (
            "bounded_cycle",
            [
                ("COMMENT", 2, "REPLYOF", "COMMENT", 1),
                ("COMMENT", 1, "REPLYOF", "COMMENT", 2),
                ("COMMENT", 3, "REPLYOF", "POST", 12),
            ],
            1,
            "cycle",
        ),
    ],
)
def test_non_tree_fill_falls_back_to_generic_path_once(
    tmp_path, capfd, name, edges, expected_count, warning_reason
):
    db, conn = create_fallback_graph(tmp_path, name, edges)
    capfd.readouterr()

    conn.execute(FILL_PATH_COUNT)

    captured = capfd.readouterr().err
    warning = "FILL REPLYOF root lookup fell back to generic path expansion"
    assert captured.count(warning) == 1
    assert warning_reason in captured
    assert list(
        conn.execute(
            "MATCH (:PERSON {id: 20})-[e:KNOWS]->(:PERSON {id: 21}) "
            "RETURN e.pathCount;",
            access_mode="r",
        )
    ) == [[expected_count]]
    conn.close()
    db.close()


@pytest.mark.parametrize(
    ("name", "edges", "expected_count", "warning_reason"),
    [
        (
            "predicate_multiple_parents",
            [
                ("COMMENT", 2, "REPLYOF", "COMMENT", 1),
                ("COMMENT", 1, "REPLYOF", "POST", 10),
                ("COMMENT", 1, "REPLYOF", "POST", 11),
                ("COMMENT", 3, "REPLYOF", "POST", 12),
            ],
            2,
            "multiple parents",
        ),
        (
            "predicate_duplicate_parent_edge",
            [
                ("COMMENT", 2, "REPLYOF", "COMMENT", 1),
                ("COMMENT", 1, "REPLYOF", "POST", 10),
                ("COMMENT", 1, "REPLYOF", "POST", 10),
                ("COMMENT", 3, "REPLYOF", "POST", 12),
            ],
            3,
            "multiple parents",
        ),
        (
            "predicate_bounded_cycle",
            [
                ("COMMENT", 2, "REPLYOF", "COMMENT", 1),
                ("COMMENT", 1, "REPLYOF", "COMMENT", 2),
                ("COMMENT", 3, "REPLYOF", "POST", 12),
            ],
            1,
            "cycle",
        ),
    ],
)
def test_non_tree_fill_with_endpoint_predicate_uses_generic_fallback(
    tmp_path, capfd, name, edges, expected_count, warning_reason
):
    db, conn = create_fallback_graph(tmp_path, name, edges)
    capfd.readouterr()

    conn.execute(FILL_PATH_COUNT_WITH_POST_PREDICATE)

    captured = capfd.readouterr().err
    warning = "FILL REPLYOF root lookup fell back to generic path expansion"
    assert captured.count(warning) == 1
    assert warning_reason in captured
    assert list(
        conn.execute(
            "MATCH (:PERSON {id: 20})-[e:KNOWS]->(:PERSON {id: 21}) "
            "RETURN e.pathCount;",
            access_mode="r",
        )
    ) == [[expected_count]]
    conn.close()
    db.close()


def test_ordinary_match_uses_generic_semantics_without_tree_warning(tmp_path, capfd):
    edges = [
        ("COMMENT", 1, "REPLYOF", "POST", 10),
        ("COMMENT", 1, "REPLYOF", "POST", 11),
    ]
    db, conn = create_fallback_graph(tmp_path, "ordinary_match", edges)
    capfd.readouterr()

    result = conn.execute(
        "MATCH (message:COMMENT)-[:REPLYOF*1..3]->(post:POST) "
        "WHERE post.id = 10 "
        "RETURN message.id, post.id ORDER BY message.id, post.id;",
        access_mode="r",
    )

    assert list(result) == [[1, 10]]
    assert "fell back to generic path expansion" not in capfd.readouterr().err
    conn.close()
    db.close()


def test_non_post_endpoint_keeps_original_path_semantics(tmp_path):
    db, conn = create_fallback_graph(
        tmp_path,
        "non_post_endpoint",
        [("COMMENT", 1, "REPLYOF", "COMMENT", 2)],
    )

    result = conn.execute(
        "MATCH (message:COMMENT)-[:REPLYOF*1..2]->(parent:COMMENT) "
        "RETURN message.id, parent.id;",
        access_mode="r",
    )

    assert list(result) == [[1, 2]]
    conn.close()
    db.close()
