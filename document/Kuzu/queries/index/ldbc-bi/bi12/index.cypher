// Initialize the complete Person count column before parameter setup.
ALTER TABLE PERSON ADD IF NOT EXISTS bi12MessageCount INT64 DEFAULT 0;
MATCH (person:PERSON) SET person.bi12MessageCount = 0;
