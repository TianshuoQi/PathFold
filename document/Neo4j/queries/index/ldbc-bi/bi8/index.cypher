// Run parameter.cypher after this schema step; rebuild when its indexed parameters change.
MATCH(n:Person) SET n.bi8MessageCount=0;
