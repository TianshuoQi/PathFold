MATCH (p:Part)<-[:PS_PART]-(ps:PartSupp)-[:PS_SUPP]->(s:Supplier)-[:S_NATION]->(n:Nation)-[:N_REGION]->(r:Region)
USING SCAN p:Part
WHERE p.size = $size AND p.type ENDS WITH $type AND r.name = $region
WITH p, min(ps.supplycost) AS minCost
MATCH (p)<-[:PS_PART]-(ps2:PartSupp)-[:PS_SUPP]->(s2:Supplier)-[:S_NATION]->(n2:Nation)-[:N_REGION]->(r2:Region)
WHERE r2.name = $region AND ps2.supplycost = minCost
RETURN s2.acctbal AS s_acctbal, s2.name AS s_name, n2.name AS n_name, p.id AS p_partkey,
       p.mfgr AS p_mfgr, s2.address AS s_address, s2.phone AS s_phone, s2.comment AS s_comment
ORDER BY s_acctbal DESC, n_name, s_name, p_partkey
LIMIT 100
