MATCH (topForum:FORUM)
WHERE topForum.{} > 0
MATCH (topForum)-[summary:BI4_MESSAGE_COUNT]->(person:PERSON)
RETURN
  person.id AS personId,
  person.firstName AS personFirstName,
  person.lastName AS personLastName,
  person.creationDate AS personCreationDate,
  summary.messageCount AS messageCount
ORDER BY
  messageCount DESC,
  personId ASC
LIMIT 100
