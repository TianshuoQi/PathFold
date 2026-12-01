MATCH (c:Customer) WITH c.tpchOrderCntFiltered AS c_count RETURN c_count, count(*) AS custdist
ORDER BY custdist DESC, c_count DESC;
