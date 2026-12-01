// BI4 ranking index: for each forum and country, the number of the forum's
// members who live in that country. Kuzu stores City and Country in PLACE.
DROP TABLE IF EXISTS BI4_FORUM_COUNTRY_MEMBERS;
CREATE REL TABLE BI4_FORUM_COUNTRY_MEMBERS(FROM FORUM TO PLACE, memberCount INT64);

MATCH (forum:FORUM)-[:HASMEMBER]->(person:PERSON)-[:ISLOCATEDIN]->(city:PLACE)-[:ISPARTOF]->(country:PLACE)
WHERE city.type = 'City' AND country.type = 'Country'
WITH forum, country, count(person) AS memberCount
CREATE (forum)-[:BI4_FORUM_COUNTRY_MEMBERS {memberCount: memberCount}]->(country);
