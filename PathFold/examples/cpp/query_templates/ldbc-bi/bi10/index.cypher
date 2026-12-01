/*ALTER TABLE PERSON ADD IF NOT EXISTS countryName STRING DEFAULT '';

MATCH (person:PERSON)
SET person.countryName = '';

MATCH (person:PERSON)-[:ISLOCATEDIN]->(:PLACE)-[:ISPARTOF]->(country:PLACE)
SET person.countryName = country.name;
*/

ALTER TABLE PERSON ADD IF NOT EXISTS countryName STRING DEFAULT "";
FILL PERSON(countryName) FROM (MATCH (n:PERSON)-[:ISLOCATEDIN]->(:PLACE)-[:ISPARTOF]->(country:PLACE) RETURN n.id, country.name);