MATCH (relatedTag:TAG)
WHERE relatedTag.{} > 0
RETURN
  relatedTag.name,
  relatedTag.{} AS count
ORDER BY
  count DESC,
  relatedTag.name ASC
LIMIT 100
