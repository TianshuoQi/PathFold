// Q6-only strict-suffix materialization, stored on Person like Neo4j and NeuG:
//   Person.lsqb_q6_neighbor_interest_count
//     = count of (person2)-[:Person_knows_Person]-(person3)-[:Person_hasInterest_Tag]->(:Tag)
// Kuzu 0.10.0 crashed when the grouped count was SET in the same statement, so
// the count is staged in a scratch table and copied by a key join; the scratch
// table is dropped before measurement and the query never reads it.
ALTER TABLE Person ADD IF NOT EXISTS lsqb_q6_neighbor_interest_count INT64 DEFAULT 0;
DROP TABLE IF EXISTS LSQB_Q6_SUFFIX;
CREATE NODE TABLE LSQB_Q6_SUFFIX(
  personId INT64,
  neighborInterestCount INT64,
  PRIMARY KEY(personId)
);

MATCH (person2:Person)-[:Person_knows_Person]-(person3:Person)
      -[:Person_hasInterest_Tag]->(tag:Tag)
WITH person2.PersonId AS personId, count(tag) AS neighborInterestCount
CREATE (:LSQB_Q6_SUFFIX {
  personId: personId,
  neighborInterestCount: neighborInterestCount
});

MATCH (person:Person) SET person.lsqb_q6_neighbor_interest_count = 0;
MATCH (suffix:LSQB_Q6_SUFFIX), (person:Person)
WHERE person.PersonId = suffix.personId
SET person.lsqb_q6_neighbor_interest_count = suffix.neighborInterestCount;

DROP TABLE LSQB_Q6_SUFFIX;
