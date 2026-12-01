// Same online-weight query for baseline and automatic-index execution.
// Window arguments stay typed; $s/$t and $arg0/$arg1 belong to pattern_agg.
MATCH (person1:PERSON {id: $person1Id}), (person2:PERSON {id: $person2Id})
OPTIONAL MATCH (person1)-[path:KNOWS* WSHORTEST(
  1.0 / (pattern_agg(
    "SUM(CASE WHEN label(m1) = 'POST' OR label(m2) = 'POST' THEN 1.0 ELSE 0.5 END)",
    "MATCH ($s)<-[:HASCREATOR]-(m1:COMMENT:POST)-[:REPLYOF]-(m2:COMMENT:POST)-[:HASCREATOR]->($t) MATCH (m1)-[:REPLYOF*0..]->(:POST)<-[:CONTAINEROF]-(f:FORUM) WHERE f.creationDate >= $arg0 AND f.creationDate <= $arg1",
    $startDate, $endDate) + 1.0)
)]-(person2)
RETURN CASE WHEN path IS NULL THEN -1.0 ELSE cost(path) END AS totalCost;
