CALL {
  UNWIND $VBI2 AS row
  RETURN apoc.map.fromPairs(collect([toString(row[0]), [row[1], row[2]]])) AS counts
}
MATCH(tag:Tag)-[:HAS_TYPE]->(:TagClass {name:$tagClass})
WITH tag,counts[toString(id(tag))][0] AS countWindow1,counts[toString(id(tag))][1] AS countWindow2
RETURN tag.name AS name,countWindow1,countWindow2,abs(countWindow1-countWindow2) AS diff
ORDER BY diff DESC,name ASC LIMIT 100
