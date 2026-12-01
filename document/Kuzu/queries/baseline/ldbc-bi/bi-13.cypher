MATCH (country:PLACE {name: $country})<-[:ISPARTOF]-(city:PLACE)<-[:ISLOCATEDIN]-(zombie:PERSON)
WHERE country.type = 'Country'
  AND city.type = 'City'
  AND CAST(zombie.creationDate AS TIMESTAMP) < CAST($endDate AS TIMESTAMP)
WITH country, zombie
OPTIONAL MATCH (zombie)<-[:HASCREATOR]-(message:POST:COMMENT)
WHERE CAST(message.creationDate AS TIMESTAMP) < CAST($endDate AS TIMESTAMP)
WITH country, zombie, count(message) AS messageCount
WITH
  country,
  zombie,
  12 * (
    date_part('year', CAST($endDate AS TIMESTAMP))
    - date_part('year', CAST(zombie.creationDate AS TIMESTAMP))
  )
    + (
      date_part('month', CAST($endDate AS TIMESTAMP))
      - date_part('month', CAST(zombie.creationDate AS TIMESTAMP))
    )
    + 1 AS months,
  messageCount
WHERE CAST(messageCount AS DOUBLE) / CAST(months AS DOUBLE) < 1.0

WITH collect(zombie.id) AS zombieIds
UNWIND zombieIds AS zombieId
MATCH (zombie:PERSON {id: zombieId})
OPTIONAL MATCH
  (zombie)<-[:HASCREATOR]-(:POST:COMMENT)<-[:LIKES]-(likerZombie:PERSON)
WHERE likerZombie.id IN zombieIds
WITH zombieIds, zombieId, count(likerZombie) AS zombieLikeCount
MATCH (zombie:PERSON {id: zombieId})
OPTIONAL MATCH
  (zombie)<-[:HASCREATOR]-(:POST:COMMENT)<-[:LIKES]-(likerPerson:PERSON)
WHERE CAST(likerPerson.creationDate AS TIMESTAMP) < CAST($endDate AS TIMESTAMP)
WITH zombieId, zombieLikeCount, count(likerPerson) AS totalLikeCount
RETURN
  zombieId,
  zombieLikeCount,
  totalLikeCount,
  CASE totalLikeCount WHEN 0 THEN 0.0 ELSE CAST(zombieLikeCount AS DOUBLE) / CAST(totalLikeCount AS DOUBLE) END AS zombieScore
ORDER BY zombieScore DESC, zombieId ASC
LIMIT 100
