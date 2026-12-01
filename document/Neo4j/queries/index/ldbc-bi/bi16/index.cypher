// Run parameter.cypher after this schema step; rebuild when its indexed parameters change.
MATCH(n:Person) SET n.bi16MessageCountA=0, n.bi16MessageCountB=0;
