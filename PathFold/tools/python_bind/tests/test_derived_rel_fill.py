from neug.database import Database


def test_chained_derived_relationship_fill_rewrite(tmp_path):
    db = Database(db_path=str(tmp_path / "chained_derived_rel_fill"), mode="w")
    conn = db.connect()
    try:
        schema = [
            "CREATE NODE TABLE COMMENT(id INT64, PRIMARY KEY(id));",
            "CREATE NODE TABLE POST(id INT64, PRIMARY KEY(id));",
            "CREATE NODE TABLE FORUM(id INT64, PRIMARY KEY(id));",
            "CREATE REL TABLE REPLYOF(FROM COMMENT TO COMMENT, FROM COMMENT TO POST, MANY_ONE);",
            "CREATE REL TABLE CONTAINEROF(FROM FORUM TO POST, ONE_MANY);",
            "CREATE REL TABLE ROOT_POST(FROM COMMENT TO POST, FROM POST TO POST, MANY_ONE);",
            "CREATE REL TABLE ROOT_FORUM(FROM COMMENT TO FORUM, FROM POST TO FORUM, MANY_ONE);",
        ]
        for statement in schema:
            conn.execute(statement)

        conn.execute(
            "CREATE (c1:COMMENT {id:1}), (c2:COMMENT {id:2}), "
            "(p:POST {id:100}), (f:FORUM {id:10});"
        )
        conn.execute(
            "MATCH (c1:COMMENT {id:1}), (p:POST {id:100}) "
            "CREATE (c1)-[:REPLYOF]->(p);"
        )
        conn.execute(
            "MATCH (c2:COMMENT {id:2}), (c1:COMMENT {id:1}) "
            "CREATE (c2)-[:REPLYOF]->(c1);"
        )
        conn.execute(
            "MATCH (f:FORUM {id:10}), (p:POST {id:100}) "
            "CREATE (f)-[:CONTAINEROF]->(p);"
        )

        query = (
            "MATCH (message:COMMENT:POST)-[:REPLYOF*0..]->(post:POST) "
            "MATCH (forum:FORUM)-[:CONTAINEROF]->(post) "
            "RETURN message.id, forum.id ORDER BY message.id;"
        )
        baseline = list(conn.execute(query))

        conn.execute(
            "FILL ROOT_POST() FROM ("
            "MATCH (post:POST)<-[:REPLYOF*0..]-(message:COMMENT:POST) "
            "RETURN DISTINCT message.id, post.id);"
        )
        conn.execute(
            "FILL ROOT_FORUM() FROM ("
            "MATCH (message:COMMENT:POST)-[:ROOT_POST]->(post:POST) "
            "MATCH (forum:FORUM)-[:CONTAINEROF]->(post) "
            "RETURN DISTINCT message.id, forum.id);"
        )

        optimized = list(conn.execute(query))
        assert baseline == [[1, 10], [2, 10], [100, 10]]
        assert optimized == baseline
    finally:
        conn.close()
        db.close()
