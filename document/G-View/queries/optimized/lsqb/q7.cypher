UNWIND $VQ7 AS row
MATCH (message:Message) WHERE id(message) = row[0]
MATCH (:Tag)<-[:HAS_TAG]-(message)-[:HAS_CREATOR]->(:Person)
RETURN coalesce(sum(
  CASE WHEN row[1] = 0 THEN 1 ELSE row[1] END *
  CASE WHEN row[2] = 0 THEN 1 ELSE row[2] END
), 0) AS count
