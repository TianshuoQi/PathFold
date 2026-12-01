MATCH (country:PLACE)<-[:ISPARTOF]-(:PLACE)<-[:ISLOCATEDIN]-(person:PERSON)<-[:HASMEMBER]-(forum:FORUM)
WHERE forum.creationDate > TIMESTAMP('{}')
WITH country, forum, count(person) AS numberOfMembers
ORDER BY numberOfMembers DESC, forum.id ASC, country.id
LIMIT 100
WITH DISTINCT forum AS topForum
MATCH (topForum)-[:HASMEMBER]->(person:PERSON)
OPTIONAL MATCH
  (topForum)-[membership:HASMEMBER]->(person),
  (topForum)-[:CONTAINEROF]->(post:POST)<-[:REPLYOF*0..]-(message:COMMENT:POST)-[:HASCREATOR]->(person)
RETURN
  person.id AS personId,
  person.firstName AS personFirstName,
  person.lastName AS personLastName,
  person.creationDate AS personCreationDate,
  count(DISTINCT message) AS messageCount
ORDER BY messageCount DESC, personId ASC
LIMIT 100
