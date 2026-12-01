MATCH (person3:Person)-[:Person_hasInterest_Tag]->(tag:Tag)
WITH person3, count(tag) AS interestCount
MATCH (person1:Person)-[:Person_knows_Person]-(person2:Person)-[:Person_knows_Person]-(person3)
WHERE id(person1) <> id(person3)
RETURN CASE WHEN count(*) = 0 THEN 0 ELSE sum(interestCount) END AS count;
