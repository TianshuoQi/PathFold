// Initialize the complete Person count column before parameter setup.
MATCH (person:Person) SET person.bi12MessageCount = 0;
