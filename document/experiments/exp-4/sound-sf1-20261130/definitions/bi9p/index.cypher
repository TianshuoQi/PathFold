ALTER TABLE POST ADD IF NOT EXISTS creatorId INT64 DEFAULT 0;
ALTER TABLE POST ADD IF NOT EXISTS creatorFirstName STRING DEFAULT '';
ALTER TABLE POST ADD IF NOT EXISTS creatorLastName STRING DEFAULT '';
FILL POST(creatorId, creatorFirstName, creatorLastName) FROM (
MATCH (person:PERSON)<-[:HASCREATOR]-(post:POST)
RETURN post.id, person.id, person.firstName, person.lastName);
