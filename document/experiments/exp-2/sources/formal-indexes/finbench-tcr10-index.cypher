// Separate indexes: per-Person distinct-company count and distinct-company
// intersection per ordered pair of different Persons in the fixed window.
ALTER TABLE Person DROP IF EXISTS tcr10InvestCompanyCount;
ALTER TABLE Person ADD tcr10InvestCompanyCount INT64 DEFAULT 0;
FILL Person(tcr10InvestCompanyCount) FROM (
  MATCH (person:Person)-[edge:PersonInvestCompany]->(company:Company)
  WHERE TIMESTAMP('2021-07-23 06:10:16.747') < edge.timestamp
    AND edge.timestamp < TIMESTAMP('2022-11-29 02:52:22.640')
  RETURN person.id, count(DISTINCT company)
);

DROP TABLE IF EXISTS FINBENCH_TCR10_INTERSECTION;
CREATE REL TABLE FINBENCH_TCR10_INTERSECTION(FROM Person TO Person, sharedCompanyCount INT64);
FILL FINBENCH_TCR10_INTERSECTION() FROM (
MATCH (person1:Person)-[edge1:PersonInvestCompany]->(company:Company)<-[edge2:PersonInvestCompany]-(person2:Person)
WHERE TIMESTAMP('2021-07-23 06:10:16.747') < edge1.timestamp AND edge1.timestamp < TIMESTAMP('2022-11-29 02:52:22.640')
  AND TIMESTAMP('2021-07-23 06:10:16.747') < edge2.timestamp AND edge2.timestamp < TIMESTAMP('2022-11-29 02:52:22.640')
  AND person1.id <> person2.id
RETURN person1.id, person2.id, count(DISTINCT company) AS sharedCompanyCount
);
