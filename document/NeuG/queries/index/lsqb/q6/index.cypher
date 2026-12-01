// Materialize only the strict Q6 suffix rooted at person2. The residual
// KNOWS traversal and the person1 <> person3 correction stay in the query.
ALTER TABLE Person ADD IF NOT EXISTS lsqb_q6_neighbor_interest_count INT64 DEFAULT 0;
FILL Person(lsqb_q6_neighbor_interest_count) FROM (
  MATCH (person2:Person)-[:Person_knows_Person]-(person3:Person)
        -[:Person_hasInterest_Tag]->(tag:Tag)
  RETURN person2.PersonId, count(tag) AS neighborInterestCount
);
