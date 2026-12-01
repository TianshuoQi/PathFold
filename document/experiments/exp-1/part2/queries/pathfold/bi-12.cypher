MATCH (person:Person)
WITH person.bi12MessageCount AS messageCount
RETURN messageCount, count(*) AS personCount
ORDER BY personCount DESC, messageCount DESC;
