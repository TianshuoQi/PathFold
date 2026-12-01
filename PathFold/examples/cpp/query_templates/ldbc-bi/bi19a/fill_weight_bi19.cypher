FILL KNOWS(weight_bi19) FROM (
  MATCH (pA:PERSON)-[knows:KNOWS]->(pB:PERSON)
  WITH pA, pB, knows,
       knows.bi14_case1_fwd + knows.bi14_case1_rev AS replyCount
  WHERE replyCount > 0
  WITH pA, pB, ROUND(40.0 - SQRT(replyCount), 0) AS score
  RETURN pA.id, pB.id, CASE WHEN score > 1.0 THEN score ELSE 1.0 END);
