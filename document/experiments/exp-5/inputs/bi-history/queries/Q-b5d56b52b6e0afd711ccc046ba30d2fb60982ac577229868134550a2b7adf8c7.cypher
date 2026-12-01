MATCH (country:PLACE)<-[:ISPARTOF]-(city:PLACE)<-[:ISLOCATEDIN]-
      (member:PERSON)<-[:HASMEMBER]-(forum:FORUM)
WHERE forum.creationDate > CAST("2010-01-16T00:00:00", "TIMESTAMP")
WITH country, forum, count(member) AS numberOfMembers
WITH forum, max(numberOfMembers) AS numberOfMembers
ORDER BY numberOfMembers DESC, forum.id ASC
LIMIT 100
WITH collect(forum) AS topForums
UNWIND topForums AS memberForum
MATCH (person:PERSON)<-[:HASMEMBER]-(memberForum)
WITH DISTINCT topForums, person
UNWIND topForums AS rootForum
OPTIONAL MATCH
  (person)<-[:HASCREATOR]-(message:COMMENT:POST)-[:REPLYOF*0..]->
  (post:POST)<-[:CONTAINEROF]-(rootForum)
WITH person, count(DISTINCT message) AS messageCount
RETURN
  person.id AS personId,
  person.firstName AS personFirstName,
  person.lastName AS personLastName,
  person.creationDate AS personCreationDate,
  messageCount
ORDER BY messageCount DESC, personId ASC
LIMIT 100
