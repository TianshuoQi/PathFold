// Preserve one edge per source path, including duplicate endpoint pairs.
// A filtered country remains available as the starting point of a BI query.
CREATE REL TABLE IF NOT EXISTS BI_PERSON_COUNTRY(FROM PERSON TO PLACE, MANY_ONE);
FILL BI_PERSON_COUNTRY() FROM (
  MATCH (person:PERSON)-[:ISLOCATEDIN]->(:PLACE)-[:ISPARTOF]->(country:PLACE)
  RETURN person.id, country.id
);
