CALL () {
  UNWIND $VQ13 AS row
  RETURN apoc.map.fromPairs(collect([toString(row[0]), row[1]])) AS counts
}
MATCH (c:Customer)
WITH c, coalesce(counts[toString(id(c))], 0.0) AS c_count
RETURN c_count, count(*) AS custdist
ORDER BY custdist DESC, c_count DESC
