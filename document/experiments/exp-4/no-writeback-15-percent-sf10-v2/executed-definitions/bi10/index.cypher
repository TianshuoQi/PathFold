// Shared with BI3: build this countryName definition once per database.
// Baseline queries use location paths; the compiler substitutes the point index.
ALTER TABLE PERSON ADD IF NOT EXISTS countryName STRING DEFAULT '';
FILL PERSON(countryName) FROM (
MATCH (country:PLACE)<-[:ISPARTOF]-(:PLACE)<-[:ISLOCATEDIN]-(person:PERSON)
RETURN person.id, country.name);
