CALL () {
  UNWIND $VQ3 AS row
  RETURN apoc.map.fromPairs(collect([toString(row[0]), row[1]])) AS country
}
MATCH (person1:Person)-[:KNOWS]-(person2:Person)-[:KNOWS]-(person3:Person)-[:KNOWS]-(person1)
WHERE country[toString(id(person1))] = country[toString(id(person2))]
  AND country[toString(id(person1))] = country[toString(id(person3))]
RETURN count(*) AS count
