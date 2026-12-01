// Separate indexes: per-Person distinct-company count and distinct-company
// intersection per ordered pair of Persons, including a Person with itself,
// in the fixed window.
MATCH (person:Person)
SET person.tcr10InvestCompanyCount = 0;

MATCH (person:Person)-[edge:invest]->(company:Company)
WHERE 1627020616747 < edge.timestamp
  AND edge.timestamp < 1669690342640
WITH person, count(DISTINCT company) AS companyCount
SET person.tcr10InvestCompanyCount = companyCount;

MATCH ()-[r:FINBENCH_TCR10_INTERSECTION]->()
CALL (r) { DELETE r } IN TRANSACTIONS OF 100000 ROWS;
MATCH (person1:Person)-[edge1:invest]->(company:Company)<-[edge2:invest]-(person2:Person)
WHERE 1627020616747 < edge1.timestamp AND edge1.timestamp < 1669690342640
  AND 1627020616747 < edge2.timestamp AND edge2.timestamp < 1669690342640
WITH person1, person2, count(DISTINCT company) AS sharedCompanyCount
CALL (person1, person2, sharedCompanyCount) {
  CREATE (person1)-[:FINBENCH_TCR10_INTERSECTION {sharedCompanyCount: sharedCompanyCount}]->(person2)
} IN TRANSACTIONS OF 100000 ROWS;
