MATCH (c1:Compound)-[:PALLIATES_CpD]-(d1:Disease)
MATCH (d1)-[:PALLIATES_CpD]-(c2:Compound)
MATCH (c2)-[:TREATS_CtD]-(d2:Disease)
RETURN count(*) AS count
