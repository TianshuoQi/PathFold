ALTER TABLE TAG DROP IF EXISTS countWindow1;
ALTER TABLE TAG DROP IF EXISTS countWindow2;
ALTER TABLE TAG ADD IF NOT EXISTS countWindow1 INT64 DEFAULT 0;
ALTER TABLE TAG ADD IF NOT EXISTS countWindow2 INT64 DEFAULT 0;
FILL /* parallel_index_task: bi2_window_1 */ TAG(countWindow1) FROM (
  MATCH (message1:COMMENT:POST)-[:HASTAG]->(tag:TAG)
  WHERE TIMESTAMP('{}') <= message1.creationDate
    AND message1.creationDate < TIMESTAMP('{}') + INTERVAL('100 DAYS')
  RETURN tag.id, count(message1) AS countWindow1
);
FILL /* parallel_index_task: bi2_window_2 */ TAG(countWindow2) FROM (
  MATCH (message2:COMMENT:POST)-[:HASTAG]->(tag:TAG)
  WHERE TIMESTAMP('{}') + INTERVAL('100 DAYS') <= message2.creationDate
    AND message2.creationDate < TIMESTAMP('{}') + INTERVAL('200 DAYS')
  RETURN tag.id, count(message2) AS countWindow2
);
