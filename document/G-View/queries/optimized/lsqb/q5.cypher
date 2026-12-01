UNWIND $VQ5 AS row
WITH row[0] AS key, collect([row[1], row[2]]) AS pairs
MATCH (message:Message) WHERE id(message) = key
WITH pairs, [(message)-[:HAS_TAG]->(tag1:Tag) | id(tag1)] AS tag1s
WHERE size(tag1s) > 0
UNWIND pairs AS pair
RETURN coalesce(sum(pair[1] * size([tag1 IN tag1s WHERE tag1 <> pair[0]])), 0) AS count
