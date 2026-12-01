MATCH
  (country:PLACE {name: $country})<-[:ISPARTOF]-(city:PLACE)<-[:ISLOCATEDIN]-
  (person:PERSON)<-[:HASMODERATOR]-(forum:FORUM)-[:CONTAINEROF]->
  (post:POST)<-[:REPLYOF*0..]-(message:POST:COMMENT)-[:HASTAG]->(:TAG)-[:HASTYPE]->(:TAGCLASS {name: $tagClass})
WHERE country.type = 'Country'
  AND city.type = 'City'
RETURN
  forum.id AS forumId,
  forum.title AS forumTitle,
  forum.creationDate AS forumCreationDate,
  person.id AS personId,
  count(DISTINCT message) AS messageCount
ORDER BY messageCount DESC, forumId ASC
LIMIT 20
