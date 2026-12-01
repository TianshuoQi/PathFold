MATCH (startPerson:PERSON {id: $personId})-[path:KNOWS* SHORTEST 1..$maxPathDistance]-(expertCandidatePerson:PERSON)
WHERE $minPathDistance <> 1 AND length(path) >= $minPathDistance
  AND length(path) <= $maxPathDistance
WITH expertCandidatePerson MATCH (message:COMMENT:POST)-[cico_r3:HASTAG]->(tag:TAG), (message)-[cico_r4:HASCREATOR]->(expertCandidatePerson), (message)-[cico_r5:HASTAG]->(cico_n1:TAG), (cico_n1)-[cico_r6:HASTYPE]->(cico_n2:TAGCLASS) WHERE (expertCandidatePerson.countryName = $country) AND (cico_n2.name = $tagClass) WITH expertCandidatePerson.id AS personId, tag.name AS tagName, count(DISTINCT message) AS messageCount WHERE ($minPathDistance <> 1) RETURN personId,tagName,messageCount
ORDER BY messageCount DESC, tagName ASC, personId ASC
LIMIT 100;
