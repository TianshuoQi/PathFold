MATCH(tag:Tag)-[:HAS_TYPE]->(:TagClass {name:$tagClass})
WITH tag,tag.bi2Window1MessageCount AS countWindow1,tag.bi2Window2MessageCount AS countWindow2
RETURN tag.name AS name,countWindow1,countWindow2,abs(countWindow1-countWindow2) AS diff
ORDER BY diff DESC,name ASC LIMIT 100;
