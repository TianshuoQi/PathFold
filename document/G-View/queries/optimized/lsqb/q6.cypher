UNWIND $VQ6 AS row
MATCH (person2:Person) WHERE id(person2) = row[0]
MATCH (person1:Person)-[:KNOWS]-(person2)
WITH person1, person2, row[1] AS neighborInterestCount, count(*) AS knowsMultiplicity
OPTIONAL MATCH (person1)-[:HAS_INTEREST]->(selfTag:Tag)
WITH person1, person2, neighborInterestCount, knowsMultiplicity, count(selfTag) AS selfInterestCount
RETURN coalesce(sum(knowsMultiplicity * (
  neighborInterestCount - knowsMultiplicity * selfInterestCount
)), 0) AS count
