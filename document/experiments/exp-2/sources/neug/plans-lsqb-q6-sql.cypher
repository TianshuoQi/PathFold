/* index_step: q6__001 */
/* access_mode: schema */
ALTER TABLE Person ADD IF NOT EXISTS lsqb_q6_neighbor_interest_count INT64 DEFAULT 0;


/* index_step: q6__002 */
/* access_mode: update */
FILL Person(lsqb_q6_neighbor_interest_count) FROM (
  MATCH (person2:Person)-[:Person_knows_Person]-(person3:Person)
        -[:Person_hasInterest_Tag]->(tag:Tag)
  RETURN person2.PersonId, count(tag) AS neighborInterestCount
);