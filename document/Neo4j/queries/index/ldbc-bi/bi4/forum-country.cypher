// BI4 ranking index: for each forum and country, the number of the forum's
// members who live in that country (the HAS_MEMBER edge fixes the match).
CYPHER runtime=slotted
MATCH ()-[rel:BI4_FORUM_COUNTRY_MEMBERS]->()
CALL (rel) {
  DELETE rel
} IN TRANSACTIONS OF 10000 ROWS;

CYPHER runtime=slotted
MATCH (forum:Forum)
CALL (forum) {
  MATCH (forum)-[:HAS_MEMBER]->(person:Person)-[:IS_LOCATED_IN]->(:City)-[:IS_PART_OF]->(country:Country)
  WITH forum, country, count(person) AS memberCount
  CREATE (forum)-[:BI4_FORUM_COUNTRY_MEMBERS {memberCount: memberCount}]->(country)
} IN TRANSACTIONS OF 2000 ROWS;
