MATCH (tag:TAG)-[:HASTYPE]->(:TAGCLASS {name: {}})
WITH
  tag,
  tag.{} AS countWindow1,
  tag.{} AS countWindow2
RETURN
  tag.name,
  countWindow1,
  countWindow2,
  CASE
    WHEN countWindow1 > countWindow2 THEN countWindow1 - countWindow2
    ELSE countWindow2 - countWindow1
  END AS diff
ORDER BY
  diff DESC,
  tag.name ASC
LIMIT 100
