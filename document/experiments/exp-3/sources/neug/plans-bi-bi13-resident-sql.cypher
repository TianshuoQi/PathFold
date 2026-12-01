// Rebuild all Person counts for this endDate, including explicit zero values.
// Country, location and Person creation date remain in the timed query.
MATCH (person:PERSON) SET person.bi13MessageCount = 0;
FILL PERSON(bi13MessageCount) FROM (
  MATCH (person:PERSON)<-[:HASCREATOR]-(message:POST:COMMENT)
  WHERE message.creationDate < TIMESTAMP('2012-12-17 00:00:00')
  RETURN person.id, count(message)
);
