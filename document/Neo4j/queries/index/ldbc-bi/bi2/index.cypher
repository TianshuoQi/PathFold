// Run parameter.cypher after this schema step; rebuild when its indexed parameters change.
MATCH(n:Tag) SET n.bi2Window1MessageCount=0, n.bi2Window2MessageCount=0;
