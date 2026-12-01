MATCH (c:Customer)
OPTIONAL MATCH (c)<-[:O_CUST]-(o:Orders)
WHERE NOT (o.comment =~ $commentPattern)
WITH c, count(o) AS c_count
RETURN c_count, count(*) AS custdist
ORDER BY custdist DESC, c_count DESC
