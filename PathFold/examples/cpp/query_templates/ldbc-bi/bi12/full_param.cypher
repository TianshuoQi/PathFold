MATCH (person:PERSON)
WITH
  person.{} AS messageCount,
  count(person) AS personCount
RETURN
  messageCount,
  personCount
ORDER BY
  personCount DESC,
  messageCount DESC
