MATCH
  (company:ORGANISATION {name: {}})<-[:WORKAT]-(person1:PERSON),
  (person2:PERSON {id: {}})
WHERE person1.id <> {}
MATCH (person1)-[path:KNOWS* WSHORTEST(bi20_weight)(r, n | WHERE r.bi20_weight <> 10000000000000.0)]-(person2)
WITH
  person1,
  min(cast(cost(path), 'DOUBLE')) AS totalWeight
RETURN
  person1.id,
  totalWeight AS totalWeight
ORDER BY
  totalWeight ASC,
  person1.id ASC
LIMIT 20
