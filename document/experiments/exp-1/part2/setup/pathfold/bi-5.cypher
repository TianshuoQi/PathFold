// BI5 PathFold setup SQL used by SF1 validation.
// Sections reproduce the authoritative repository source verbatim.
// Shared static sections run once for the entire optimized BI library.
// Parameter sections run with each authoritative parameter group outside timing.
// Common imported indexes are in import-schema.cypher and exist on both sides.

// SOURCE: Neo4j/queries/index/ldbc-bi/bi5/index.cypher
// PHASE: static: Message likeCount/replyCount for all Message, once
// SHA256: 7cee2d4c4151b2cddc5b3222b1adb939707d36a0522a67cb22aab24238ceb3e4
// Source-aligned with Kuzu queries/index/ldbc-bi/bi5/index.cypher.
MATCH (message:Message)
CALL {
  WITH message
  REMOVE message.likeCount, message.replyCount
} IN TRANSACTIONS OF 10000 ROWS;

MATCH (message:Post)
CALL {
  WITH message
  WITH message, count { MATCH (message)<-[:LIKES]-(:Person) } AS cnt
  SET message.likeCount = cnt
} IN TRANSACTIONS OF 10000 ROWS;

MATCH (message:Comment)
CALL {
  WITH message
  WITH message, count { MATCH (message)<-[:LIKES]-(:Person) } AS cnt
  SET message.likeCount = cnt
} IN TRANSACTIONS OF 10000 ROWS;

MATCH (message:Post)
CALL {
  WITH message
  WITH message, count { MATCH (message)<-[:REPLY_OF]-(:Comment) } AS cnt
  SET message.replyCount = cnt
} IN TRANSACTIONS OF 10000 ROWS;

MATCH (message:Comment)
CALL {
  WITH message
  WITH message, count { MATCH (message)<-[:REPLY_OF]-(:Comment) } AS cnt
  SET message.replyCount = cnt
} IN TRANSACTIONS OF 10000 ROWS;
