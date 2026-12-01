MATCH (person:PERSON)
WHERE person.{} > 0
RETURN
  person.id,
  person.{} AS score,
  person.{} AS friendsScore
ORDER BY
  score + friendsScore DESC,
  person.id ASC
LIMIT 100
