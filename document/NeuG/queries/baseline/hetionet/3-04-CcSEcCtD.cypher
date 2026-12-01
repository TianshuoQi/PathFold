MATCH (c1:Compound)-[:CAUSES_CcSE]-(se:SideEffect)
MATCH (se)-[:CAUSES_CcSE]-(c2:Compound)
MATCH (c2)-[:TREATS_CtD]-(d:Disease)
RETURN count(*) AS count
