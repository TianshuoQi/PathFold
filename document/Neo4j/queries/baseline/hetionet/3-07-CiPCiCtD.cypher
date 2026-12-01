MATCH (c1:Compound)-[:INCLUDES_PCiC]-(pc:PharmacologicClass)
MATCH (pc)-[:INCLUDES_PCiC]-(c2:Compound)
MATCH (c2)-[:TREATS_CtD]-(d:Disease)
RETURN count(*) AS count
