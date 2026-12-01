MATCH (person1:PERSON)
WHERE person1.{} > 0
  AND person1.{} <= {}
  AND person1.{} > 0
  AND person1.{} <= {}
RETURN
  person1.id,
  person1.{} AS messageCountA,
  person1.{} AS messageCountB
ORDER BY messageCountA + messageCountB DESC, person1.id ASC
LIMIT 20
