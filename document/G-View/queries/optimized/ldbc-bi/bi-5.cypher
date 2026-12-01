MATCH (tag:Tag {name: $tag})<-[:HAS_TAG]-(tagged:Message)
WITH apoc.map.fromPairs(collect([toString(id(tagged)), true])) AS relevant
CALL (relevant) {
  UNWIND $VBI5 AS r
  WITH r WHERE relevant[toString(r[0])] = true
  RETURN apoc.map.fromPairs(collect([toString(r[0]), [r[1], r[2]]])) AS counts
}
MATCH (tag:Tag {name: $tag})<-[:HAS_TAG]-(message:Message)-[:HAS_CREATOR]->(person:Person)
WITH person,
     count(message) AS messageCount,
     sum(counts[toString(id(message))][0]) AS likeCount,
     sum(counts[toString(id(message))][1]) AS replyCount
RETURN
  person.id,
  replyCount,
  likeCount,
  messageCount,
  1 * messageCount + 2 * replyCount + 10 * likeCount AS score
ORDER BY
  score DESC,
  person.id ASC
LIMIT 100
