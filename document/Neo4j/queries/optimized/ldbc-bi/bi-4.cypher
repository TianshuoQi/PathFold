MATCH (forum:Forum)-[BI4_FORUM_COUNTRY_MEMBERS:BI4_FORUM_COUNTRY_MEMBERS]->(country:Place) WHERE (forum.creationDate > $date) WITH country, forum, BI4_FORUM_COUNTRY_MEMBERS.memberCount AS numberOfMembers WITH forum, max(numberOfMembers) AS numberOfMembers
ORDER BY numberOfMembers DESC, forum.id ASC
LIMIT 100 WITH forum AS topForum WITH collect(topForum) AS topForums CALL (topForums) {
 UNWIND topForums AS forum
 MATCH (forum)-[:HAS_MEMBER]->(person:Person)
 RETURN person, 0 AS messages, 1 AS member
 UNION ALL UNWIND topForums AS forum MATCH (forum)-[cico_r1:BI4_MESSAGE_COUNT]->(person:Person) WITH forum, person, max(cico_r1.messageCount) AS messageCount, topForums RETURN person, messageCount AS messages, 0 AS member
}
WITH person, sum(messages) AS messageCount, max(member) AS isMember
WHERE isMember = 1 WITH person, messageCount ORDER BY messageCount DESC, person.id ASC LIMIT 100 RETURN person.id AS personId, person.firstName AS personFirstName,
 person.lastName AS personLastName, person.creationDate AS personCreationDate, messageCount
ORDER BY messageCount DESC, personId ASC;
