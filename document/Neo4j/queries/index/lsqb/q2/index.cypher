MATCH ()-[knows:KNOWS]->()
CALL (knows) {
  REMOVE knows.q2_count, knows.q2_cnt_fwd, knows.q2_cnt_rev
} IN TRANSACTIONS OF 10000 ROWS;

// Bind the stored KNOWS direction before aggregating. This avoids the old
// author-pair EagerAggregation followed by a second aggregation on KNOWS.
MATCH (replyAuthor:Person)-[knows:KNOWS]->(postAuthor:Person),
      (replyAuthor)<-[:HAS_CREATOR]-(comment:Comment)
      -[:REPLY_OF]->(:Post)-[:HAS_CREATOR]->(postAuthor)
WITH knows, count(comment) AS replyCount
CALL (knows, replyCount) {
  SET knows.q2_cnt_fwd = replyCount
} IN TRANSACTIONS OF 10000 ROWS;

MATCH (person1:Person)-[knows:KNOWS]->(person2:Person),
      (person2)<-[:HAS_CREATOR]-(comment:Comment)
      -[:REPLY_OF]->(:Post)-[:HAS_CREATOR]->(person1)
WITH knows, count(comment) AS replyCount
CALL (knows, replyCount) {
  SET knows.q2_cnt_rev = replyCount
} IN TRANSACTIONS OF 10000 ROWS;
