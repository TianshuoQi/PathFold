MATCH (:PLACE {name: '{}'})<-[:ISPARTOF]-(:PLACE)
      <-[:ISLOCATEDIN]-(person:PERSON)<-[:HASMODERATOR]-(forum:FORUM)
      -[summary:BI3_FORUM_TAGCLASS]->(:TAGCLASS {name: '{}'})
RETURN forum.id, forum.title, forum.creationDate, person.id,
       summary.messageCount AS messageCount
ORDER BY messageCount DESC, forum.id ASC
LIMIT 20
