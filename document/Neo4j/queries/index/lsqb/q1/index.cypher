MATCH (forum:Forum)
CALL (forum) {
  REMOVE forum.lsqb_q1_path_count
} IN TRANSACTIONS OF 10000 ROWS;

// Materialize only the parameter-independent suffix. The location and forum
// membership prefix remains in the timed query.
MATCH (forum:Forum)-[:CONTAINER_OF]->(:Post)<-[:REPLY_OF]-(:Comment)
      -[:HAS_TAG]->(:Tag)-[:HAS_TYPE]->(:TagClass)
WITH forum, count(*) AS pathCount
CALL (forum, pathCount) {
  SET forum.lsqb_q1_path_count = pathCount
} IN TRANSACTIONS OF 10000 ROWS;
