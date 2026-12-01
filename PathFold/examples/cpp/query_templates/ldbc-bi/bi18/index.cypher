DROP TABLE IF EXISTS bi18_index;
CREATE REL TABLE bi18_index(FROM PERSON TO PERSON, mutualFriendCount INT64 DEFAULT 0);
FILL bi18_index() FROM (
  MATCH
    (tag:TAG {name: $tag})<-[:HASINTEREST]-(person1:PERSON)-[:KNOWS]-(mutualFriend:PERSON)-[:KNOWS]-(person2:PERSON)-[:HASINTEREST]->(tag)
  WHERE person1 <> person2
    AND NOT (person1)-[:KNOWS]-(person2)
  RETURN DISTINCT person1.id, person2.id, cast(0, 'INT64')
);
FILL bi18_index(mutualFriendCount) FROM (
  MATCH
    (tag:TAG {name: $tag})<-[:HASINTEREST]-(person1:PERSON)-[idx:bi18_index]->(person2:PERSON)-[:HASINTEREST]->(tag)
  WITH person1, idx, person2
  MATCH (person1)-[:KNOWS]-(mutualFriend:PERSON)-[:KNOWS]-(person2)
  RETURN person1.id, person2.id, count(DISTINCT mutualFriend) AS mutualFriendCount
);
