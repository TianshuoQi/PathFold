// Store the full Q8 path count per ordered Tag1 -> Tag2 pair.
// The anti-edge and both tag-edge multiplicities are part of setup.
MATCH ()-[result:LSQB_Q8_TAG_PAIR]->()
CALL (result) { DELETE result } IN TRANSACTIONS OF 10000 ROWS;

MATCH (tag1:Tag)<-[:HAS_TAG]-(message:Message)
      <-[:REPLY_OF]-(comment:Comment)-[:HAS_TAG]->(tag2:Tag)
WHERE NOT EXISTS { MATCH (comment)-[:HAS_TAG]->(tag1) }
  AND tag1 <> tag2
WITH tag1, tag2, count(*) AS pathCount
CALL (tag1, tag2, pathCount) {
  CREATE (tag1)-[:LSQB_Q8_TAG_PAIR {pathCount:pathCount}]->(tag2)
} IN TRANSACTIONS OF 10000 ROWS;
