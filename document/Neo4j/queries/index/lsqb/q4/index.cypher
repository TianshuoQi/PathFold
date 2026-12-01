// Source-aligned with Kuzu queries/index/lsqb/q4/index.cypher.
MATCH (message:Message) REMOVE message.q4_msg_cnt;
MATCH (message:Message)<-[:LIKES]-(:Person),
      (message)<-[:REPLY_OF]-(:Comment)
WITH message, count(*) AS cnt
SET message.q4_msg_cnt = cnt;

// Range index on the stored count: Q4 seeks the messages with a count (q4_msg_cnt > 0).
CREATE RANGE INDEX lsqb_message_q4_msg_cnt IF NOT EXISTS FOR (n:Message) ON (n.q4_msg_cnt);
CALL db.awaitIndexes(3600);
