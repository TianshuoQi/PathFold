#!/usr/bin/env python3

import re

import pytest

from neug.database import Database


def applied_indexes(log):
    return re.findall(r"Successfully applied [^:\n]*index[^:\n]*: (\S+)", log)


def create_database(tmp_path, name, max_thread_num):
    db_dir = tmp_path / name
    db_dir.mkdir()
    db = Database(
        db_path=str(db_dir), mode="w", max_thread_num=max_thread_num
    )
    return db, db.connect()


@pytest.mark.parametrize("max_thread_num", [1, 4])
def test_person_country_id_matches_path_ground_truth_and_rewrite(
    tmp_path, capfd, max_thread_num
):
    db, conn = create_database(
        tmp_path, f"country_id_ground_truth_{max_thread_num}", max_thread_num
    )
    try:
        conn.execute(
            "CREATE NODE TABLE PERSON("
            "id INT64, countryId INT64 DEFAULT 0, PRIMARY KEY(id));"
        )
        conn.execute("CREATE NODE TABLE PLACE(id INT64, PRIMARY KEY(id));")
        conn.execute("CREATE REL TABLE ISLOCATEDIN(FROM PERSON TO PLACE);")
        conn.execute("CREATE REL TABLE ISPARTOF(FROM PLACE TO PLACE);")
        conn.execute(
            "CREATE (:PERSON {id: 1}), (:PERSON {id: 2}), (:PERSON {id: 3}), "
            "(:PLACE {id: 10}), (:PLACE {id: 11}), "
            "(:PLACE {id: 100}), (:PLACE {id: 200});"
        )
        for person_id, city_id in [(1, 10), (2, 11), (3, 10)]:
            conn.execute(
                f"MATCH (p:PERSON {{id: {person_id}}}), "
                f"(city:PLACE {{id: {city_id}}}) "
                "CREATE (p)-[:ISLOCATEDIN]->(city);"
            )
        for city_id, country_id in [(10, 100), (11, 200)]:
            conn.execute(
                f"MATCH (city:PLACE {{id: {city_id}}}), "
                f"(country:PLACE {{id: {country_id}}}) "
                "CREATE (city)-[:ISPARTOF]->(country);"
            )

        source_query = (
            "MATCH (person:PERSON)-[:ISLOCATEDIN]->(:PLACE)"
            "-[:ISPARTOF]->(country:PLACE) "
            "RETURN person.id, country.id ORDER BY person.id;"
        )
        ground_truth = list(conn.execute(source_query, access_mode="r"))
        assert ground_truth == [[1, 100], [2, 200], [3, 100]]

        conn.execute(
            "FILL PERSON(countryId) FROM ("
            "MATCH (person:PERSON)-[:ISLOCATEDIN]->(:PLACE)"
            "-[:ISPARTOF]->(country:PLACE) "
            "RETURN person.id, country.id);"
        )
        materialized = list(
            conn.execute(
                "MATCH (person:PERSON) "
                "RETURN person.id, person.countryId ORDER BY person.id;",
                access_mode="r",
            )
        )
        assert materialized == ground_truth

        capfd.readouterr()
        rewritten_result = list(conn.execute(source_query, access_mode="r"))
        rewrite_log = capfd.readouterr().err
        assert "Successfully applied index rewrite" in rewrite_log
        assert rewritten_result == ground_truth
    finally:
        conn.close()
        db.close()


@pytest.mark.parametrize("max_thread_num", [1, 4])
def test_creator_likes_count_matches_ground_truth_and_rewrite(
    tmp_path, capfd, max_thread_num
):
    db, conn = create_database(
        tmp_path, f"creator_likes_ground_truth_{max_thread_num}", max_thread_num
    )
    try:
        conn.execute(
            "CREATE NODE TABLE PERSON("
            "id INT64, likeCount INT64 DEFAULT 0, PRIMARY KEY(id));"
        )
        conn.execute("CREATE NODE TABLE COMMENT(id INT64, PRIMARY KEY(id));")
        conn.execute("CREATE NODE TABLE POST(id INT64, PRIMARY KEY(id));")
        conn.execute(
            "CREATE REL TABLE HASCREATOR("
            "FROM COMMENT TO PERSON, FROM POST TO PERSON);"
        )
        conn.execute(
            "CREATE REL TABLE LIKES("
            "FROM PERSON TO COMMENT, FROM PERSON TO POST);"
        )
        conn.execute(
            "CREATE (:PERSON {id: 1}), (:PERSON {id: 2}), "
            "(:PERSON {id: 3}), (:COMMENT {id: 10}), "
            "(:COMMENT {id: 11}), (:POST {id: 20});"
        )
        for message_label, message_id, creator_id in [
            ("COMMENT", 10, 1),
            ("COMMENT", 11, 1),
            ("POST", 20, 2),
        ]:
            conn.execute(
                f"MATCH (message:{message_label} {{id: {message_id}}}), "
                f"(creator:PERSON {{id: {creator_id}}}) "
                "CREATE (message)-[:HASCREATOR]->(creator);"
            )
        for liker_id, message_label, message_id in [
            (2, "COMMENT", 10),
            (3, "COMMENT", 10),
            (3, "COMMENT", 11),
            (1, "POST", 20),
        ]:
            conn.execute(
                f"MATCH (liker:PERSON {{id: {liker_id}}}), "
                f"(message:{message_label} {{id: {message_id}}}) "
                "CREATE (liker)-[:LIKES]->(message);"
            )

        source_query = (
            "MATCH (person:PERSON)<-[:HASCREATOR]-"
            "(message:COMMENT:POST)<-[:LIKES]-(:PERSON) "
            "RETURN person.id, count(message) ORDER BY person.id;"
        )
        ground_truth = list(conn.execute(source_query, access_mode="r"))
        assert ground_truth == [[1, 3], [2, 1]]

        conn.execute(
            "FILL PERSON(likeCount) FROM ("
            "MATCH (person:PERSON)<-[:HASCREATOR]-"
            "(message:COMMENT:POST)<-[:LIKES]-(:PERSON) "
            "RETURN person.id, count(message));"
        )
        assert list(
            conn.execute(
                "MATCH (person:PERSON) "
                "RETURN person.id, person.likeCount ORDER BY person.id;",
                access_mode="r",
            )
        ) == [[1, 3], [2, 1], [3, 0]]

        capfd.readouterr()
        rewritten_result = list(conn.execute(source_query, access_mode="r"))
        rewrite_log = capfd.readouterr().err
        assert "Successfully applied index rewrite" in rewrite_log
        assert rewritten_result == ground_truth
    finally:
        conn.close()
        db.close()


@pytest.mark.parametrize("max_thread_num", [1, 4])
def test_derived_relationship_matches_path_ground_truth_and_rewrite(
    tmp_path, capfd, max_thread_num
):
    db, conn = create_database(
        tmp_path, f"root_post_ground_truth_{max_thread_num}", max_thread_num
    )
    try:
        conn.execute("CREATE NODE TABLE COMMENT(id INT64, PRIMARY KEY(id));")
        conn.execute("CREATE NODE TABLE POST(id INT64, PRIMARY KEY(id));")
        conn.execute(
            "CREATE REL TABLE REPLYOF("
            "FROM COMMENT TO COMMENT, FROM COMMENT TO POST);"
        )
        conn.execute(
            "CREATE REL TABLE ROOT_POST("
            "FROM COMMENT TO POST, FROM POST TO POST);"
        )
        conn.execute(
            "CREATE (:COMMENT {id: 1}), (:COMMENT {id: 2}), "
            "(:COMMENT {id: 3}), (:POST {id: 10}), (:POST {id: 11});"
        )
        for source_label, source_id, destination_label, destination_id in [
            ("COMMENT", 1, "COMMENT", 2),
            ("COMMENT", 2, "POST", 10),
            ("COMMENT", 3, "POST", 11),
        ]:
            conn.execute(
                f"MATCH (source:{source_label} {{id: {source_id}}}), "
                f"(destination:{destination_label} {{id: {destination_id}}}) "
                "CREATE (source)-[:REPLYOF]->(destination);"
            )

        source_query = (
            "MATCH (post:POST)<-[:REPLYOF*0..]-(message:COMMENT:POST) "
            "RETURN DISTINCT message.id, post.id "
            "ORDER BY message.id, post.id;"
        )
        ground_truth = list(conn.execute(source_query, access_mode="r"))
        assert ground_truth == [
            [1, 10],
            [2, 10],
            [3, 11],
            [10, 10],
            [11, 11],
        ]

        conn.execute(
            "FILL ROOT_POST() FROM ("
            "MATCH (post:POST)<-[:REPLYOF*0..]-(message:COMMENT:POST) "
            "RETURN DISTINCT message.id, post.id);"
        )
        materialized = list(
            conn.execute(
                "MATCH (message:COMMENT:POST)-[:ROOT_POST]->(post:POST) "
                "RETURN message.id, post.id ORDER BY message.id, post.id;",
                access_mode="r",
            )
        )
        assert materialized == ground_truth

        capfd.readouterr()
        rewritten_result = list(conn.execute(source_query, access_mode="r"))
        rewrite_log = capfd.readouterr().err
        assert "Successfully applied index rewrite" in rewrite_log
        assert rewritten_result == ground_truth
    finally:
        conn.close()
        db.close()


@pytest.mark.parametrize("max_thread_num", [1, 4])
def test_node_fill_rewrite_does_not_reuse_stale_match(
    tmp_path, capfd, max_thread_num
):
    db, conn = create_database(
        tmp_path, f"node_fill_stale_match_{max_thread_num}", max_thread_num
    )
    try:
        conn.execute(
            "CREATE NODE TABLE PERSON("
            "id INT64, countryName STRING DEFAULT '', PRIMARY KEY(id));"
        )
        conn.execute(
            "CREATE NODE TABLE MESSAGE(id INT64, PRIMARY KEY(id));"
        )
        conn.execute(
            "CREATE NODE TABLE PLACE("
            "id INT64, name STRING, PRIMARY KEY(id));"
        )
        conn.execute(
            "CREATE REL TABLE ISLOCATEDIN("
            "FROM PERSON TO PLACE, FROM MESSAGE TO PLACE);"
        )
        conn.execute(
            "CREATE REL TABLE ISPARTOF(FROM PLACE TO PLACE);"
        )
        conn.execute(
            "CREATE REL TABLE HASCREATOR(FROM MESSAGE TO PERSON);"
        )
        conn.execute(
            "CREATE (:PERSON {id: 1}), (:MESSAGE {id: 2}), "
            "(:PLACE {id: 10, name: 'City'}), "
            "(:PLACE {id: 100, name: 'Scotland'}), "
            "(:PLACE {id: 200, name: 'Norway'});"
        )
        conn.execute(
            "MATCH (p:PERSON {id: 1}), (city:PLACE {id: 10}) "
            "CREATE (p)-[:ISLOCATEDIN]->(city);"
        )
        conn.execute(
            "MATCH (city:PLACE {id: 10}), "
            "(country:PLACE {id: 100}) "
            "CREATE (city)-[:ISPARTOF]->(country);"
        )
        conn.execute(
            "MATCH (message:MESSAGE {id: 2}), "
            "(country:PLACE {id: 200}), (p:PERSON {id: 1}) "
            "CREATE (message)-[:ISLOCATEDIN]->(country), "
            "(message)-[:HASCREATOR]->(p);"
        )

        source_query = (
            "MATCH (message:MESSAGE)-[:HASCREATOR]->(person:PERSON)"
            "-[:ISLOCATEDIN]->(:PLACE)-[:ISPARTOF]->"
            "(homeCountry:PLACE), "
            "(message)-[:ISLOCATEDIN]->(messageCountry:PLACE) "
            "WITH person, messageCountry, homeCountry "
            "WHERE messageCountry.name = 'Norway' "
            "AND homeCountry.name <> 'Norway' "
            "RETURN person.id, messageCountry.name, homeCountry.name;"
        )
        ground_truth = list(conn.execute(source_query, access_mode="r"))
        assert ground_truth == [[1, "Norway", "Scotland"]]

        conn.execute(
            "FILL PERSON(countryName) FROM ("
            "MATCH (person:PERSON)-[:ISLOCATEDIN]->(:PLACE)"
            "-[:ISPARTOF]->(country:PLACE) "
            "RETURN person.id, country.name);"
        )
        assert list(
            conn.execute(
                "MATCH (person:PERSON) "
                "RETURN person.id, person.countryName;",
                access_mode="r",
            )
        ) == [[1, "Scotland"]]

        capfd.readouterr()
        rewritten_result = list(conn.execute(source_query, access_mode="r"))
        rewrite_log = capfd.readouterr().err
        # homeCountry is still projected, so replacing its path would remove a
        # live variable. The safe behavior is to keep the original graph query.
        assert rewrite_log.count("Successfully applied index rewrite") == 0
        assert rewritten_result == ground_truth
    finally:
        conn.close()
        db.close()


@pytest.mark.parametrize("max_thread_num", [1, 4])
def test_relationship_aggregate_rewrite_preserves_projected_path(
    tmp_path, capfd, max_thread_num
):
    db, conn = create_database(
        tmp_path, f"relationship_aggregate_{max_thread_num}", max_thread_num
    )
    try:
        conn.execute("CREATE NODE TABLE PERSON(id INT64, PRIMARY KEY(id));")
        conn.execute(
            "CREATE NODE TABLE COMPANY("
            "id INT64, totalRatio DOUBLE DEFAULT 0.0, PRIMARY KEY(id));"
        )
        conn.execute(
            "CREATE REL TABLE INVEST("
            "FROM PERSON TO COMPANY, ratio DOUBLE);"
        )
        conn.execute(
            "CREATE (:PERSON {id: 1}), (:PERSON {id: 2}), "
            "(:COMPANY {id: 10});"
        )
        conn.execute(
            "MATCH (p1:PERSON {id: 1}), (company:COMPANY {id: 10}) "
            "CREATE (p1)-[:INVEST {ratio: 2.0}]->(company);"
        )
        conn.execute(
            "MATCH (p2:PERSON {id: 2}), (company:COMPANY {id: 10}) "
            "CREATE (p2)-[:INVEST {ratio: 3.0}]->(company);"
        )

        conn.execute(
            "FILL COMPANY(totalRatio) FROM ("
            "MATCH (:PERSON)-[edge:INVEST]->(company:COMPANY) "
            "RETURN company.id, sum(edge.ratio));"
        )
        source_query = (
            "MATCH (:PERSON {id: 1})-[pathEdge:INVEST]->(company:COMPANY) "
            "WITH company, pathEdge "
            "MATCH (:PERSON)-[denominator:INVEST]->(company) "
            "WITH company, pathEdge, sum(denominator.ratio) AS totalRatio "
            "RETURN company.id, pathEdge.ratio / totalRatio;"
        )

        capfd.readouterr()
        result = list(conn.execute(source_query, access_mode="r"))
        rewrite_log = capfd.readouterr().err
        assert "Successfully applied index rewrite" in rewrite_log
        assert result[0][0] == 10
        assert result[0][1] == pytest.approx(0.4)

        # Repeating the outer row makes the denominator 10. The stored sum
        # is 5, so substituting it once for the whole group would yield 0.4.
        repeated = source_query.replace("MATCH (:PERSON {id: 1})",
                                        "UNWIND [1, 2] AS copy MATCH (:PERSON {id: 1})")
        repeated_rows = list(conn.execute(repeated, access_mode="r"))
        assert len(repeated_rows) == 1
        assert repeated_rows[0][1] == pytest.approx(0.2)
    finally:
        conn.close()
        db.close()


@pytest.mark.parametrize("max_thread_num", [1, 4])
def test_multiple_aggregate_columns_keep_distinct_rewrite_names(
    tmp_path, capfd, max_thread_num
):
    db, conn = create_database(
        tmp_path, f"multiple_aggregates_{max_thread_num}", max_thread_num
    )
    try:
        conn.execute(
            "CREATE NODE TABLE PERSON("
            "id INT64, loanAmount DOUBLE DEFAULT 0.0, "
            "loanCount INT64 DEFAULT 0, PRIMARY KEY(id));"
        )
        conn.execute("CREATE NODE TABLE LOAN(id INT64, amount DOUBLE, PRIMARY KEY(id));")
        conn.execute("CREATE REL TABLE APPLY(FROM PERSON TO LOAN);")
        conn.execute(
            "CREATE (:PERSON {id: 1}), "
            "(:LOAN {id: 10, amount: 20.0}), "
            "(:LOAN {id: 11, amount: 30.0});"
        )
        conn.execute(
            "MATCH (person:PERSON {id: 1}), (loan:LOAN) "
            "CREATE (person)-[:APPLY]->(loan);"
        )

        source_query = (
            "MATCH (person:PERSON {id: 1})-[:APPLY]->(loan:LOAN) "
            "RETURN sum(loan.amount), count(loan);"
        )
        ground_truth = list(conn.execute(source_query, access_mode="r"))
        assert ground_truth == [[50.0, 2]]
        conn.execute(
            "FILL PERSON(loanAmount, loanCount) FROM ("
            "MATCH (person:PERSON)-[:APPLY]->(loan:LOAN) "
            "RETURN person.id, sum(loan.amount), count(loan));"
        )

        capfd.readouterr()
        result = list(conn.execute(source_query, access_mode="r"))
        rewrite_log = capfd.readouterr().err
        assert "Successfully applied index rewrite" in rewrite_log
        assert result == ground_truth
    finally:
        conn.close()
        db.close()


@pytest.mark.parametrize("max_thread_num", [1, 4])
def test_two_fill_aggregate_parts_rewrite_aliases_inside_case(
    tmp_path, capfd, max_thread_num
):
    db, conn = create_database(
        tmp_path, f"two_fill_aggregate_case_{max_thread_num}", max_thread_num
    )
    try:
        conn.execute(
            "CREATE NODE TABLE ACCOUNT("
            "id INT64, inCount INT64 DEFAULT 0, inAmount DOUBLE DEFAULT 0.0, "
            "outCount INT64 DEFAULT 0, outAmount DOUBLE DEFAULT 0.0, "
            "PRIMARY KEY(id));"
        )
        conn.execute(
            "CREATE REL TABLE TRANSFER("
            "FROM ACCOUNT TO ACCOUNT, amount DOUBLE);"
        )
        conn.execute(
            "CREATE REL TABLE WITHDRAW("
            "FROM ACCOUNT TO ACCOUNT, amount DOUBLE);"
        )
        conn.execute(
            "CREATE (:ACCOUNT {id: 1}), (:ACCOUNT {id: 2}), "
            "(:ACCOUNT {id: 3}), (:ACCOUNT {id: 4});"
        )
        conn.execute(
            "MATCH (source:ACCOUNT {id: 2}), (target:ACCOUNT {id: 1}) "
            "CREATE (source)-[:TRANSFER {amount: 5.0}]->(target);"
        )
        conn.execute(
            "MATCH (source:ACCOUNT {id: 1}), (target:ACCOUNT {id: 2}) "
            "CREATE (source)-[:TRANSFER {amount: 4.0}]->(target);"
        )
        conn.execute(
            "MATCH (source:ACCOUNT {id: 1}), (target:ACCOUNT {id: 3}) "
            "CREATE (source)-[:WITHDRAW {amount: 6.0}]->(target);"
        )

        source_query = (
            "MATCH (account:ACCOUNT {id: $id}) "
            "OPTIONAL MATCH (:ACCOUNT)-[edge1:TRANSFER|WITHDRAW]->(account) "
            "WHERE edge1.amount > 0.0 "
            "WITH account, count(edge1) AS inCount, "
            "sum(edge1.amount) AS inAmount "
            "OPTIONAL MATCH (account)-[edge2:TRANSFER|WITHDRAW]->(:ACCOUNT) "
            "WHERE edge2.amount > 0.0 "
            "WITH inCount, inAmount, count(edge2) AS outCount, "
            "sum(edge2.amount) AS outAmount "
            "RETURN inCount * outCount AS numSrc, "
            "inCount * outCount AS numDst, "
            "CASE WHEN inCount = 0 OR outCount = 0 THEN null "
            "ELSE round(1.0 * inAmount * outCount / "
            "(outAmount * inCount), 3) END AS inOutRatio;"
        )
        ground_truth = {
            account_id: list(
                conn.execute(
                    source_query,
                    parameters={"id": account_id},
                    access_mode="r",
                )
            )
            for account_id in (1, 4)
        }
        assert ground_truth[1] == [[2, 2, pytest.approx(1.0)]]
        assert ground_truth[4] == [[0, 0, None]]

        conn.execute(
            "FILL ACCOUNT(inCount, inAmount) FROM ("
            "MATCH (:ACCOUNT)-[edge:TRANSFER|WITHDRAW]->(account:ACCOUNT) "
            "WHERE edge.amount > 0.0 "
            "RETURN account.id, count(edge), sum(edge.amount));"
        )
        conn.execute(
            "FILL ACCOUNT(outCount, outAmount) FROM ("
            "MATCH (account:ACCOUNT)-[edge:TRANSFER|WITHDRAW]->(:ACCOUNT) "
            "WHERE edge.amount > 0.0 "
            "RETURN account.id, count(edge), sum(edge.amount));"
        )

        capfd.readouterr()
        rewritten = {
            account_id: list(
                conn.execute(
                    source_query,
                    parameters={"id": account_id},
                    access_mode="r",
                )
            )
            for account_id in (1, 4)
        }
        rewrite_log = capfd.readouterr().err
        names = set(applied_indexes(rewrite_log))
        assert len(names) == 2
        assert any(name.startswith("fill_ACCOUNT_inCount_inAmount_") for name in names)
        assert any(name.startswith("fill_ACCOUNT_outCount_outAmount_") for name in names)
        assert rewritten == ground_truth
    finally:
        conn.close()
        db.close()


@pytest.mark.parametrize("max_thread_num", [1, 4])
def test_four_direction_aware_rel_aggregates_all_rewrite(
    tmp_path, capfd, max_thread_num
):
    db, conn = create_database(
        tmp_path, f"four_rel_aggregates_{max_thread_num}", max_thread_num
    )
    try:
        conn.execute("CREATE NODE TABLE PERSON(id INT64, PRIMARY KEY(id));")
        conn.execute("CREATE NODE TABLE EVENT(id INT64, PRIMARY KEY(id));")
        conn.execute(
            "CREATE REL TABLE KNOWS("
            "FROM PERSON TO PERSON, "
            "count1_fwd INT64 DEFAULT 0, count1_rev INT64 DEFAULT 0, "
            "count2_fwd INT64 DEFAULT 0, count2_rev INT64 DEFAULT 0, "
            "count3_fwd INT64 DEFAULT 0, count3_rev INT64 DEFAULT 0, "
            "count4_fwd INT64 DEFAULT 0, count4_rev INT64 DEFAULT 0);"
        )
        for index_num in range(1, 5):
            conn.execute(
                f"CREATE REL TABLE OUT{index_num}(FROM PERSON TO EVENT);"
            )
            conn.execute(
                f"CREATE REL TABLE IN{index_num}(FROM EVENT TO PERSON);"
            )
        conn.execute(
            "CREATE (:PERSON {id: 1}), (:PERSON {id: 2}), "
            "(:EVENT {id: 11}), (:EVENT {id: 12}), "
            "(:EVENT {id: 13}), (:EVENT {id: 14});"
        )
        conn.execute(
            "MATCH (person1:PERSON {id: 1}), (person2:PERSON {id: 2}) "
            "CREATE (person1)-[:KNOWS]->(person2);"
        )
        for index_num in range(1, 5):
            source_id, destination_id = (
                (1, 2) if index_num == 1 else (2, 1)
            )
            conn.execute(
                f"MATCH (source:PERSON {{id: {source_id}}}), "
                f"(destination:PERSON {{id: {destination_id}}}), "
                f"(event:EVENT {{id: {10 + index_num}}}) "
                f"CREATE (source)-[:OUT{index_num}]->(event), "
                f"(event)-[:IN{index_num}]->(destination);"
            )

        source_query = (
            "MATCH (person1:PERSON {id: 1})-[knows:KNOWS]-"
            "(person2:PERSON) "
            "OPTIONAL MATCH (person1)-[:OUT1]->(event1:EVENT)"
            "-[:IN1]->(person2) "
            "OPTIONAL MATCH (person2)-[:OUT2]->(event2:EVENT)"
            "-[:IN2]->(person1) "
            "OPTIONAL MATCH (person2)-[:OUT3]->(event3:EVENT)"
            "-[:IN3]->(person1) "
            "OPTIONAL MATCH (person2)-[:OUT4]->(event4:EVENT)"
            "-[:IN4]->(person1) "
            "WITH person1, person2, "
            "CASE WHEN count(event1) = 0 THEN 0 ELSE 1 END + "
            "CASE WHEN count(event2) = 0 THEN 0 ELSE 2 END + "
            "CASE WHEN count(event3) = 0 THEN 0 ELSE 4 END + "
            "CASE WHEN count(event4) = 0 THEN 0 ELSE 8 END AS score "
            "RETURN person1.id, person2.id, score;"
        )
        ground_truth = list(conn.execute(source_query, access_mode="r"))
        assert ground_truth == [[1, 2, 15]]

        for index_num in range(1, 5):
            conn.execute(
                f"FILL KNOWS(count{index_num}_fwd) FROM ("
                "MATCH (person1:PERSON)-[:KNOWS]->(person2:PERSON) "
                "WITH person1, person2 "
                f"MATCH (person1)-[:OUT{index_num}]->(event:EVENT)"
                f"-[:IN{index_num}]->(person2) "
                "RETURN person1.id, person2.id, count(event));"
            )
            conn.execute(
                f"FILL KNOWS(count{index_num}_rev) FROM ("
                "MATCH (person1:PERSON)-[:KNOWS]->(person2:PERSON) "
                "WITH person1, person2 "
                f"MATCH (person2)-[:OUT{index_num}]->(event:EVENT)"
                f"-[:IN{index_num}]->(person1) "
                "RETURN person1.id, person2.id, count(event));"
            )

        capfd.readouterr()
        rewritten = list(conn.execute(source_query, access_mode="r"))
        rewrite_log = capfd.readouterr().err
        names = applied_indexes(rewrite_log)
        assert len(names) == 4
        for number in range(1, 5):
            assert any(name.startswith(f"fill_KNOWS_count{number}_") for name in names)
        assert rewritten == ground_truth
    finally:
        conn.close()
        db.close()


@pytest.mark.parametrize("max_thread_num", [1, 4])
def test_direction_aware_rel_index_reused_with_reversed_endpoints(
    tmp_path, capfd, max_thread_num
):
    db, conn = create_database(
        tmp_path, f"reversed_rel_endpoints_{max_thread_num}", max_thread_num
    )
    try:
        conn.execute("CREATE NODE TABLE PERSON(id INT64, PRIMARY KEY(id));")
        conn.execute("CREATE NODE TABLE EVENT(id INT64, PRIMARY KEY(id));")
        conn.execute(
            "CREATE REL TABLE KNOWS("
            "FROM PERSON TO PERSON, "
            "count3_fwd INT64 DEFAULT 0, count3_rev INT64 DEFAULT 0);"
        )
        conn.execute("CREATE REL TABLE LIKES(FROM PERSON TO EVENT);")
        conn.execute("CREATE REL TABLE HASCREATOR(FROM EVENT TO PERSON);")
        conn.execute(
            "CREATE (:PERSON {id: 1}), (:PERSON {id: 2}), "
            "(:EVENT {id: 11}), (:EVENT {id: 12});"
        )
        conn.execute(
            "MATCH (person1:PERSON {id: 1}), (person2:PERSON {id: 2}), "
            "(event1:EVENT {id: 11}), (event2:EVENT {id: 12}) "
            "CREATE (person1)-[:KNOWS]->(person2), "
            "(person1)-[:LIKES]->(event1), "
            "(event1)-[:HASCREATOR]->(person2);"
        )

        source_query = (
            "MATCH (person1:PERSON {id: 1})-[knows:KNOWS]-"
            "(person2:PERSON) "
            "OPTIONAL MATCH (person1)-[:LIKES]->(event3:EVENT)"
            "-[:HASCREATOR]->(person2) "
            "OPTIONAL MATCH (person1)<-[:HASCREATOR]-(event4:EVENT)"
            "<-[:LIKES]-(person2) "
            "WITH person1, person2, "
            "CASE WHEN count(event3) = 0 THEN 0 ELSE 10 END + "
            "CASE WHEN count(event4) = 0 THEN 0 ELSE 1 END AS score "
            "RETURN person1.id, person2.id, score;"
        )
        ground_truth = list(conn.execute(source_query, access_mode="r"))
        assert ground_truth == [[1, 2, 10]]

        conn.execute(
            "FILL KNOWS(count3_fwd) FROM ("
            "MATCH (person1:PERSON)-[:KNOWS]->(person2:PERSON) "
            "WITH person1, person2 "
            "MATCH (person1)-[:LIKES]->(event:EVENT)"
            "-[:HASCREATOR]->(person2) "
            "RETURN person1.id, person2.id, count(event));"
        )
        conn.execute(
            "FILL KNOWS(count3_rev) FROM ("
            "MATCH (person1:PERSON)-[:KNOWS]->(person2:PERSON) "
            "WITH person1, person2 "
            "MATCH (person2)-[:LIKES]->(event:EVENT)"
            "-[:HASCREATOR]->(person1) "
            "RETURN person1.id, person2.id, count(event));"
        )

        capfd.readouterr()
        rewritten = list(conn.execute(source_query, access_mode="r"))
        rewrite_log = capfd.readouterr().err
        names = applied_indexes(rewrite_log)
        assert len(names) == 2 and names[0] == names[1]
        assert names[0].startswith("fill_KNOWS_count3_")
        assert rewritten == ground_truth
    finally:
        conn.close()
        db.close()
