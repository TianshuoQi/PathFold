MATCH (country:Country)<-[:IS_PART_OF]-(:City)<-[:IS_LOCATED_IN]-
      (member:Person)<-[:HAS_MEMBER]-(forum:Forum)
WHERE forum.creationDate > $date
WITH country, forum, count(member) AS numberOfMembers
WITH forum, max(numberOfMembers) AS numberOfMembers
ORDER BY numberOfMembers DESC, forum.id ASC
LIMIT 100
WITH forum AS topForum
WITH collect(topForum) AS topForums
CALL (topForums) {
 UNWIND topForums AS forum
 MATCH (forum)-[:HAS_MEMBER]->(person:Person)
 RETURN person, 0 AS messages, 1 AS member
 UNION ALL
 UNWIND topForums AS forum
 MATCH (forum)-[:CONTAINER_OF]->(:Post)<-[:REPLY_OF*0..]-(message:Message)-[:HAS_CREATOR]->(person:Person)
 WITH forum, person, count(DISTINCT message) AS messageCount
 RETURN person, messageCount AS messages, 0 AS member
}
WITH person, sum(messages) AS messageCount, max(member) AS isMember
WHERE isMember = 1
WITH person, messageCount ORDER BY messageCount DESC, person.id ASC LIMIT 100
RETURN person.id AS personId, person.firstName AS personFirstName,
 person.lastName AS personLastName, person.creationDate AS personCreationDate, messageCount
ORDER BY messageCount DESC, personId ASC
