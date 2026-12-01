MATCH (person:Person {id: $id})-[:own]->(pAcc:Account)
USING INDEX person:Person(id)
WITH collect(id(pAcc)) AS owned
UNWIND $VTCR13 AS row
WITH owned, row WHERE row[0] IN owned
MATCH (compAcc:Account) WHERE id(compAcc) = row[1]
WITH compAcc, sum(row[2] * size([a IN owned WHERE a = row[0]])) AS totalAmount
RETURN compAcc.id AS compAccountId, round(totalAmount * 1000.0) / 1000.0 AS sumEdge2Amount
ORDER BY sumEdge2Amount DESC, toInteger(compAccountId) ASC
