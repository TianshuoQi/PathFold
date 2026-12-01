MATCH (account:Account)
CALL (account) {
  SET account.tcr7InCount = 0,
      account.tcr7InAmount = 0.0,
      account.tcr7OutCount = 0,
      account.tcr7OutAmount = 0.0
  REMOVE account.tcr7PathCount
  REMOVE account.tcr7InOutRatio
} IN TRANSACTIONS OF 10000 ROWS;

MATCH (:Account)-[edge:transfer|withdraw]->(account:Account)
WHERE 1627020616747 < edge.timestamp
  AND edge.timestamp < 1669690342640
  AND edge.amount > 0.0
WITH account, count(edge) AS edgeCount, sum(edge.amount) AS edgeAmount
CALL (account, edgeCount, edgeAmount) {
  SET account.tcr7InCount = edgeCount,
      account.tcr7InAmount = edgeAmount
} IN TRANSACTIONS OF 10000 ROWS;

MATCH (account:Account)-[edge:transfer|withdraw]->(:Account)
WHERE 1627020616747 < edge.timestamp
  AND edge.timestamp < 1669690342640
  AND edge.amount > 0.0
WITH account, count(edge) AS edgeCount, sum(edge.amount) AS edgeAmount
CALL (account, edgeCount, edgeAmount) {
  SET account.tcr7OutCount = edgeCount,
      account.tcr7OutAmount = edgeAmount
} IN TRANSACTIONS OF 10000 ROWS;
