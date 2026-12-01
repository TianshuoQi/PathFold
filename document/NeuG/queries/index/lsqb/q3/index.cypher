// Store each Person country as a Person attribute so Q3 compares attributes
// instead of traversing Person -> City -> Country.
ALTER TABLE Person ADD IF NOT EXISTS countryId INT64 DEFAULT -1;
FILL Person(countryId) FROM (
  MATCH (person:Person)-[:Person_isLocatedIn_City]->(:City)-[:City_isPartOf_Country]->(country:Country)
  RETURN person.PersonId, country.CountryId
);
