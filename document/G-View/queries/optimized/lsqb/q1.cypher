UNWIND $VQ1 AS row
MATCH (forum:Forum) WHERE id(forum) = row[0]
MATCH (:Country)<-[:IS_PART_OF]-(:City)<-[:IS_LOCATED_IN]-(:Person)<-[:HAS_MEMBER]-(forum)
RETURN coalesce(sum(row[1]), 0) AS count
