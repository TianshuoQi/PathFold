// Run parameter.cypher after this schema step; rebuild when its indexed parameters change.
ALTER TABLE PERSON ADD IF NOT EXISTS bi16MessageCountA INT64 DEFAULT 0;
ALTER TABLE PERSON ADD IF NOT EXISTS bi16MessageCountB INT64 DEFAULT 0;
