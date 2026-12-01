CYPHER runtime=slotted

MATCH (forum:Forum)
WHERE forum.creationDate > $date AND forum.bi4MaxCountryMemberCount > 0
WITH forum ORDER BY forum.bi4MaxCountryMemberCount DESC, forum.id ASC LIMIT 100
WITH forum AS topForum
WITH collect(topForum) AS topForums
CALL (topForums) {
 UNWIND topForums AS forum
 MATCH (forum)-[:HAS_MEMBER]->(person:Person)
 RETURN person, 0 AS messages, 1 AS member
 UNION ALL
 UNWIND topForums AS forum
 MATCH (forum)-[aggregate:BI4_MESSAGE_COUNT]->(person:Person)
 RETURN person, aggregate.messageCount AS messages, 0 AS member
}
WITH person, sum(messages) AS messageCount, max(member) AS isMember
WHERE isMember = 1
WITH person, messageCount ORDER BY messageCount DESC, person.id ASC LIMIT 100
RETURN person.id AS personId, person.firstName AS personFirstName,
 person.lastName AS personLastName, person.creationDate AS personCreationDate, messageCount
ORDER BY messageCount DESC, personId ASC
