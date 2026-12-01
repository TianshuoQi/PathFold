// Separate indexes: per-Person distinct-company count and distinct-company
// intersection per ordered pair of Persons, including a Person with itself,
// in the fixed window.
ALTER TABLE Person DROP IF EXISTS tcr10InvestCompanyCount;
ALTER TABLE Person ADD tcr10InvestCompanyCount INT64 DEFAULT 0;

MATCH (person:Person)
SET person.tcr10InvestCompanyCount = 0;

MATCH (person:Person)-[edge:PersonInvestCompany]->(company:Company)
WHERE CAST('2021-07-23 06:10:16.747' AS TIMESTAMP) < edge.timestamp
  AND edge.timestamp < CAST('2022-11-29 02:52:22.640' AS TIMESTAMP)
WITH person, count(DISTINCT company) AS companyCount
SET person.tcr10InvestCompanyCount = companyCount;

DROP TABLE IF EXISTS FINBENCH_TCR10_INTERSECTION;
CREATE REL TABLE FINBENCH_TCR10_INTERSECTION(FROM Person TO Person, sharedCompanyCount INT64);
MATCH (person1:Person)-[edge1:PersonInvestCompany]->(company:Company)<-[edge2:PersonInvestCompany]-(person2:Person)
WHERE CAST('2021-07-23 06:10:16.747' AS TIMESTAMP) < edge1.timestamp AND edge1.timestamp < CAST('2022-11-29 02:52:22.640' AS TIMESTAMP)
  AND CAST('2021-07-23 06:10:16.747' AS TIMESTAMP) < edge2.timestamp AND edge2.timestamp < CAST('2022-11-29 02:52:22.640' AS TIMESTAMP)
WITH person1, person2, count(DISTINCT company) AS sharedCompanyCount
CREATE (person1)-[:FINBENCH_TCR10_INTERSECTION {sharedCompanyCount: sharedCompanyCount}]->(person2);
