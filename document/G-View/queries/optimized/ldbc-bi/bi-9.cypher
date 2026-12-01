CALL {
  UNWIND $VR AS rootRow
  MATCH (post:Post) WHERE id(post) = rootRow[0]
    AND post.creationDate >= $startDate AND post.creationDate <= $endDate
  MATCH (reply:Message) WHERE id(reply) = rootRow[1]
    AND reply.creationDate >= $startDate AND reply.creationDate <= $endDate
  RETURN collect([id(post), id(reply)]) AS pairs
}
WITH pairs, apoc.map.fromPairs([x IN pairs | [toString(x[0]), true]]) AS posts
CALL (posts) {
  UNWIND $VPC AS r
  WITH r WHERE posts[toString(r[0])] = true
  RETURN apoc.map.fromPairs(collect([toString(r[0]), r[1]])) AS creators
}
UNWIND pairs AS x
MATCH (person:Person) WHERE id(person) = creators[toString(x[0])]
RETURN
  person.id AS `person.id`,
  person.firstName AS `person.firstName`,
  person.lastName AS `person.lastName`,
  count(DISTINCT x[0]) AS threadCount,
  count(DISTINCT x[1]) AS messageCount
ORDER BY
  messageCount DESC,
  `person.id` ASC
LIMIT 100
