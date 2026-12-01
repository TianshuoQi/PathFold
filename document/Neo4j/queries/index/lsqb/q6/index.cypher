// Q6-only strict-suffix materialization.
//
// Store only the count of
//   (person2)-[:KNOWS]-(person3)-[:HAS_INTEREST]->(:Tag)
// on person2. The optimized query still computes person1's interest count,
// traverses (person1)-[:KNOWS]-(person2), applies the person1 <> person3
// correction, and performs the final aggregation at query time.
MATCH (person:Person)
REMOVE person.lsqb_q6_neighbor_interest_count;

// Remove properties created by the superseded edge-contribution definition.
MATCH ()-[knows:KNOWS]->()
REMOVE knows.lsqb_q6_count_fwd,
       knows.lsqb_q6_count_rev;

MATCH (person:Person)
CALL {
  WITH person
  WITH person,
       count {
         MATCH (person)-[:KNOWS]-(neighbor:Person)
               -[:HAS_INTEREST]->(:Tag)
       } AS neighborInterestCount
  SET person.lsqb_q6_neighbor_interest_count = neighborInterestCount
} IN TRANSACTIONS OF 10000 ROWS;
