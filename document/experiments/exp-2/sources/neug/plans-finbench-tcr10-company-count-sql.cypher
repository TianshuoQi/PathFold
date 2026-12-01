ALTER TABLE Person ADD tcr10InvestCompanyCount INT64 DEFAULT 0;
FILL Person(tcr10InvestCompanyCount) FROM (
  MATCH (person:Person)-[edge:PersonInvestCompany]->(company:Company)
  WHERE TIMESTAMP('2021-07-23 06:10:16.747') < edge.timestamp
    AND edge.timestamp < TIMESTAMP('2022-11-29 02:52:22.640')
  RETURN person.id, count(DISTINCT company)
);