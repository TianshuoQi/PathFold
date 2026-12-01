CREATE REL TABLE FINBENCH_TCR10_INTERSECTION(FROM Person TO Person, sharedCompanyCount INT64);
FILL FINBENCH_TCR10_INTERSECTION() FROM (
MATCH (person1:Person)-[edge1:PersonInvestCompany]->(company:Company)<-[edge2:PersonInvestCompany]-(person2:Person)
WHERE TIMESTAMP('2021-07-23 06:10:16.747') < edge1.timestamp AND edge1.timestamp < TIMESTAMP('2022-11-29 02:52:22.640')
  AND TIMESTAMP('2021-07-23 06:10:16.747') < edge2.timestamp AND edge2.timestamp < TIMESTAMP('2022-11-29 02:52:22.640')
  AND person1.id <> person2.id
RETURN person1.id, person2.id, count(DISTINCT company) AS sharedCompanyCount
);