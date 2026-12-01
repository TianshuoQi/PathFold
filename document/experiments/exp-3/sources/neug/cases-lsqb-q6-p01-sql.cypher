// Algebraically equivalent Q6 form. It does not reference the materialized
// property: NeuG's rewriter replaces the strict person2 suffix aggregate with
// the installed FILL while leaving the first KNOWS edge and correction live.
MATCH (person1:Person)
OPTIONAL MATCH (person1)-[:Person_hasInterest_Tag]->(selfTag:Tag)
WITH person1, count(selfTag) AS selfInterestCount
MATCH (person1)-[knows:Person_knows_Person]-(person2:Person),
      (person2)-[:Person_knows_Person]-(person3:Person)
      -[:Person_hasInterest_Tag]->(tag:Tag)
WITH knows, person1, person2, selfInterestCount,
     count(tag) AS neighborInterestCount
RETURN sum(neighborInterestCount - selfInterestCount) AS count