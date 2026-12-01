MATCH (message:Message)-[cico_r2:HAS_TAG]->(cico_n1:Tag), (message)-[cico_r3:HAS_CREATOR]->(creator:Person) WHERE (message.q4_msg_cnt > 0) RETURN sum(message.q4_msg_cnt) AS `count`
