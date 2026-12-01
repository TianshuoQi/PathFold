FILL PERSON({}) FROM (
  MATCH (person1:PERSON)<-[:HASCREATOR]-(messageA:COMMENT:POST)-[:HASTAG]->(:TAG {name: {}})
  WHERE {} <= messageA.creationDate
    AND messageA.creationDate < {}
  WITH person1.id AS personId, count(DISTINCT messageA) AS messageCount
  WHERE messageCount > 0
  RETURN personId, messageCount AS {}
);
FILL PERSON({}) FROM (
  MATCH (tagA:TAG {name: {}})
  MATCH (person1:PERSON)-[:KNOWS]-(person2A:PERSON)<-[:HASCREATOR]-(message2A:COMMENT:POST)-[:HASTAG]->(tagA)
  WHERE {} <= message2A.creationDate
    AND message2A.creationDate < {}
  WITH person1.id AS personId, count(DISTINCT person2A) AS personCount
  WHERE personCount > 0
  RETURN personId, personCount AS {}
);
FILL PERSON({}) FROM (
  MATCH (person1:PERSON)<-[:HASCREATOR]-(messageB:COMMENT:POST)-[:HASTAG]->(:TAG {name: {}})
  WHERE {} <= messageB.creationDate
    AND messageB.creationDate < {}
  WITH person1.id AS personId, count(DISTINCT messageB) AS messageCount
  WHERE messageCount > 0
  RETURN personId, messageCount AS {}
);
FILL PERSON({}) FROM (
  MATCH (tagB:TAG {name: {}})
  MATCH (person1:PERSON)-[:KNOWS]-(person2B:PERSON)<-[:HASCREATOR]-(message2B:COMMENT:POST)-[:HASTAG]->(tagB)
  WHERE {} <= message2B.creationDate
    AND message2B.creationDate < {}
  WITH person1.id AS personId, count(DISTINCT person2B) AS personCount
  WHERE personCount > 0
  RETURN personId, personCount AS {}
);
