// Run parameter.cypher after this schema step; rebuild when its indexed parameters change.
ALTER TABLE TAG ADD IF NOT EXISTS bi2Window1MessageCount INT64 DEFAULT 0;
ALTER TABLE TAG ADD IF NOT EXISTS bi2Window2MessageCount INT64 DEFAULT 0;
