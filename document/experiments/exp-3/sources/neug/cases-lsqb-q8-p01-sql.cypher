// Match the anti-edge prefix FILL; the second tag is joined online.
MATCH (tag1:Tag)<-[:Post_hasTag_Tag|:Comment_hasTag_Tag]-(message:Post:Comment)
      <-[:Comment_replyOf_Post|:Comment_replyOf_Comment]-(comment:Comment)
WHERE NOT EXISTS { MATCH (comment)-[:Comment_hasTag_Tag]->(tag1) }
WITH comment, tag1, count(*) AS prefixCount
MATCH (comment)-[:Comment_hasTag_Tag]->(tag2:Tag)
WHERE id(tag1) <> id(tag2)
RETURN sum(prefixCount) AS count