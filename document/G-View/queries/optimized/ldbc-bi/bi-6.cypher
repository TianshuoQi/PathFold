MATCH (tag:Tag {name: $tag})<-[:HAS_TAG]-(message1:Message)-[:HAS_CREATOR]->(person1:Person)
OPTIONAL MATCH (message1)<-[:LIKES]-(person2:Person)
WITH person1, collect(DISTINCT person2) AS likers
WITH collect([person1, likers]) AS rows
CALL {
  UNWIND $VP AS row
  RETURN apoc.map.fromPairs(collect([toString(row[0]), row[1]])) AS counts
}
UNWIND rows AS x
WITH counts, x[0] AS person1, x[1] AS likers
RETURN
  person1.id,
  reduce(
    authorityScore = 0,
    person2 IN likers |
      authorityScore + coalesce(counts[toString(id(person2))], 0)
  ) AS authorityScore
ORDER BY
  authorityScore DESC,
  person1.id ASC
LIMIT 100
