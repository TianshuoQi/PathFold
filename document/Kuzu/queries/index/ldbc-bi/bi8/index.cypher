// Run parameter.cypher after this schema step; rebuild when its indexed parameters change.
ALTER TABLE PERSON ADD IF NOT EXISTS bi8MessageCount INT64 DEFAULT 0;
