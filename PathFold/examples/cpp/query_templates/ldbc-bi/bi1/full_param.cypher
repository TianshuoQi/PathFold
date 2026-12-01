MATCH (:COMMENT:POST)-[precomputed:{}]->(:PERSON)
RETURN
  precomputed.year AS year,
  precomputed.isComment AS isComment,
  precomputed.lengthCategory AS lengthCategory,
  precomputed.messageCount AS messageCount,
  1.0 * precomputed.sumMessageLength / precomputed.messageCount AS averageMessageLength,
  precomputed.sumMessageLength AS sumMessageLength,
  1.0 * precomputed.messageCount / precomputed.totalMessageCount AS percentageOfMessages
ORDER BY
  year DESC,
  isComment ASC,
  lengthCategory ASC
limit 1;
