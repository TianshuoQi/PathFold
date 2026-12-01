MATCH (a:Person)-[r:Person_knows_Person]->(b:Person) RETURN (COALESCE(sum(r.q2_cnt_fwd), 0) + COALESCE(sum(r.q2_cnt_rev), 0)) AS `count`;
