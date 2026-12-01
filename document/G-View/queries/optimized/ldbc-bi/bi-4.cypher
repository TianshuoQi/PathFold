UNWIND $VFC AS r
MATCH (forum:Forum) WHERE id(forum) = r[1] AND forum.creationDate > $date
WITH r[0] AS country, forum, r[2] AS numberOfMembers
WITH forum, max(numberOfMembers) AS numberOfMembers
ORDER BY numberOfMembers DESC, forum.id ASC
LIMIT 100
WITH forum AS topForum
WITH collect(topForum) AS topForums
WITH topForums, apoc.map.fromPairs([f IN topForums | [toString(id(f)), true]]) AS top
CALL (topForums, top) {
 UNWIND topForums AS forum
 MATCH (forum)-[:HAS_MEMBER]->(person:Person)
 RETURN person, 0 AS messages, 1 AS member
 UNION ALL
 UNWIND $VM AS record
 WITH record WHERE top[toString(record[0])] = true
 MATCH (person:Person) WHERE id(person) = record[1]
 RETURN person, record[2] AS messages, 0 AS member
}
WITH person, sum(messages) AS messageCount, max(member) AS isMember
WHERE isMember = 1
WITH person, messageCount ORDER BY messageCount DESC, person.id ASC LIMIT 100
RETURN person.id AS personId, person.firstName AS personFirstName,
 person.lastName AS personLastName, person.creationDate AS personCreationDate, messageCount
ORDER BY messageCount DESC, personId ASC
