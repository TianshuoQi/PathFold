MATCH (a:Person)-[r:KNOWS]->(b:Person) RETURN (sum(r.q2_cnt_fwd) + sum(r.q2_cnt_rev)) AS `count`;
