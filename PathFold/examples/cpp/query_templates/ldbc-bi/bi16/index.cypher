ALTER TABLE PERSON DROP IF EXISTS bi16MessageCountA;
ALTER TABLE PERSON DROP IF EXISTS bi16FriendCountA;
ALTER TABLE PERSON ADD IF NOT EXISTS bi16MessageCountA INT64 DEFAULT 0;
ALTER TABLE PERSON ADD IF NOT EXISTS bi16FriendCountA INT64 DEFAULT 0;

MATCH (person1:PERSON)<-[:HASCREATOR]-(messageA:COMMENT:POST)-[:HASTAG]->(:TAG {name: $tagA})
WHERE $dateA <= messageA.creationDate
  AND messageA.creationDate < $dateAEnd
WITH person1, count(DISTINCT messageA) AS messageCountA
SET person1.bi16MessageCountA = messageCountA;

MATCH (tagA:TAG {name: $tagA})
MATCH (person1:PERSON)
OPTIONAL MATCH (person1)-[:KNOWS]-(person2A:PERSON)<-[:HASCREATOR]-(message2A:COMMENT:POST)-[:HASTAG]->(tagA)
WHERE $dateA <= message2A.creationDate
  AND message2A.creationDate < $dateAEnd
WITH person1, count(DISTINCT person2A) AS friendCountA
SET person1.bi16FriendCountA = friendCountA;
