// BI10 PathFold setup SQL used by SF1 validation.
// Sections reproduce the authoritative repository source verbatim.
// Shared static sections run once for the entire optimized BI library.
// Parameter sections run with each authoritative parameter group outside timing.
// Common imported indexes are in import-schema.cypher and exist on both sides.

// SOURCE: Neo4j/queries/index/ldbc-bi/bi10/index.cypher
// PHASE: static: Person.countryName, once
// SHA256: c37ba81299debddf82af678b86bf83017ab2317fff9eb1e6acd7efee3c3fb7b3
// Materialize each person's country name for BI10.
MATCH (person:Person) REMOVE person.countryName;
MATCH (person:Person)-[:IS_LOCATED_IN]->(:City)-[:IS_PART_OF]->(country:Country)
SET person.countryName = country.name;
