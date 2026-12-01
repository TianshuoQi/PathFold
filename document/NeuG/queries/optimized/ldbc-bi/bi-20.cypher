MATCH
  (company:ORGANISATION {name: '{}'})<-[:WORKAT]-(person1:PERSON),
  (person2:PERSON {id: {}})
WHERE person1.id <> {}
MATCH (person1)-[path:KNOWS* WSHORTEST(1.0 + pattern_agg('min(abs(a.classYear-b.classYear))', '($s)-[a:STUDYAT]->(:ORGANISATION)<-[b:STUDYAT]-($t)'))(r, n | WHERE pattern_agg('count', '($s)-[a:STUDYAT]->(:ORGANISATION)<-[b:STUDYAT]-($t)') > 0)]-(person2)
WITH person1, min(cast(cost(path), 'DOUBLE')) AS totalWeight
WITH min(totalWeight) AS minWeight,
     collect([cast(person1.id, 'STRING'), cast(totalWeight, 'STRING')]) AS results
UNWIND results AS result
WITH cast(result[0], 'INT64') AS person1Id,
     cast(result[1], 'DOUBLE') AS totalWeight, minWeight
WHERE totalWeight = minWeight
RETURN person1Id, totalWeight
ORDER BY person1Id ASC
LIMIT 20
