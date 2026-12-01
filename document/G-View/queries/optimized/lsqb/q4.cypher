UNWIND $VQ4 AS row
MATCH (message:Message) WHERE id(message) = row[0]
MATCH (:Tag)<-[:HAS_TAG]-(message)-[:HAS_CREATOR]->(:Person)
RETURN coalesce(sum(row[1]), 0) AS count
