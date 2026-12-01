ALTER TABLE PERSON ADD IF NOT EXISTS countryName STRING;
MATCH(p:PERSON) SET p.countryName=NULL;
MATCH(p:PERSON)-[:ISLOCATEDIN]->(city:PLACE)-[:ISPARTOF]->(country:PLACE)
WHERE city.type='City' AND country.type='Country'
SET p.countryName=country.name;
