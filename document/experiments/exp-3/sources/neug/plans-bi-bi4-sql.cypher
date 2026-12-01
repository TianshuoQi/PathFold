DROP TABLE IF EXISTS BI4_MESSAGE_COUNT;
CREATE REL TABLE IF NOT EXISTS BI4_MESSAGE_COUNT(
  FROM FORUM TO PERSON,
  messageCount INT64
);
FILL BI4_MESSAGE_COUNT() FROM (
  MATCH
    (forum:FORUM)-[:CONTAINEROF]->(post:POST)<-[:REPLYOF*0..]-
    (message:COMMENT:POST)-[:HASCREATOR]->(person:PERSON)
  RETURN forum.id, person.id, count(DISTINCT message)
);

// Rank forums independently of the query date. Rebuild after membership or
// member-location changes; forums without a country-member group stay at zero.
ALTER TABLE FORUM ADD IF NOT EXISTS bi4MaxCountryMemberCount INT64 DEFAULT 0;
MATCH (forum:FORUM) SET forum.bi4MaxCountryMemberCount = 0;
MATCH (country:PLACE)<-[:ISPARTOF]-(city:PLACE)<-[:ISLOCATEDIN]-
      (member:PERSON)<-[:HASMEMBER]-(forum:FORUM)
WITH country, forum, count(member) AS numberOfMembers
WITH forum, max(numberOfMembers) AS maxCountryMembers
SET forum.bi4MaxCountryMemberCount = maxCountryMembers;
