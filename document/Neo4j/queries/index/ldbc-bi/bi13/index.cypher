// The parameter-specific message count is populated by parameter.cypher.
DROP INDEX bi13_person_country_name IF EXISTS;
MATCH (person:Person) REMOVE person.bi13MessageCount;
