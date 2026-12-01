// The parameter-specific message count is populated by parameter.cypher.
ALTER TABLE PERSON DROP IF EXISTS bi13MessageCount;
ALTER TABLE PERSON ADD bi13MessageCount INT64 DEFAULT 0;
