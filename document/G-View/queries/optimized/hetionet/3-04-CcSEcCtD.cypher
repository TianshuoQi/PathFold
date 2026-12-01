UNWIND $VH_3_04 AS row
MATCH (se:SideEffect) WHERE id(se) = row[0]
MATCH (se)-[:CAUSES_CcSE]-(c2:Compound)
MATCH (c2)-[:TREATS_CtD]-(d:Disease)
RETURN coalesce(sum(row[1]), 0) AS count
