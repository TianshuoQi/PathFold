DROP TABLE IF EXISTS {};
CREATE REL TABLE {}(
  FROM COMMENT TO PERSON,
  FROM POST TO PERSON,
  year INT64,
  isComment BOOL,
  lengthCategory INT64,
  messageCount INT64,
  sumMessageLength INT32,
  totalMessageCount INT64
);
