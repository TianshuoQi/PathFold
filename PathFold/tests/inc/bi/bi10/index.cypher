ALTER TABLE PERSON ADD IF NOT EXISTS countryName STRING DEFAULT '';
FILL PERSON(countryName) FROM (
  MATCH (person:PERSON)-[:ISLOCATEDIN]->(:PLACE)-[:ISPARTOF]->(country:PLACE)
  RETURN person.id, country.name
);
