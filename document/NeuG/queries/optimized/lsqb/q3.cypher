MATCH (person1:Person)-[:Person_knows_Person]-(person2:Person)-[:Person_knows_Person]-(person3:Person)-[:Person_knows_Person]-(person1)
WHERE person1.countryId = person2.countryId
  AND person2.countryId = person3.countryId
  AND person1.countryId <> -1
RETURN count(*) AS count;
