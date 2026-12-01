/* index_step: q2__001 */
/* access_mode: schema */
ALTER TABLE Person_knows_Person ADD IF NOT EXISTS q2_cnt_fwd INT64 DEFAULT 0;


/* index_step: q2__002 */
/* access_mode: schema */
ALTER TABLE Person_knows_Person ADD IF NOT EXISTS q2_cnt_rev INT64 DEFAULT 0;


/* index_step: q2__003 */
/* access_mode: update */
/* parallel_index_task: q2__003 */
/* parallel_index_threads: 64 */
/* parallel_index_memory_reservation_gib: 8 */
FILL Person_knows_Person(q2_cnt_fwd) FROM (
  MATCH (person1:Person)-[:Person_knows_Person]->(person2:Person)
  WITH person1, person2
  MATCH (person1)<-[:Comment_hasCreator_Person]-(comment:Comment)
        -[:Comment_replyOf_Post]->(:Post)-[:Post_hasCreator_Person]->(person2)
  RETURN person1.PersonId, person2.PersonId, count(comment) AS cnt
);


/* index_step: q2__004 */
/* access_mode: update */
/* parallel_index_task: q2__004 */
/* parallel_index_threads: 64 */
/* parallel_index_memory_reservation_gib: 8 */
FILL Person_knows_Person(q2_cnt_rev) FROM (
  MATCH (person1:Person)-[:Person_knows_Person]->(person2:Person)
  WITH person1, person2
  MATCH (person2)<-[:Comment_hasCreator_Person]-(comment:Comment)
        -[:Comment_replyOf_Post]->(:Post)-[:Post_hasCreator_Person]->(person1)
  RETURN person1.PersonId, person2.PersonId, count(comment) AS cnt
);