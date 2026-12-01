/* index_step: bi4__001 */
/* access_mode: schema */
DROP TABLE IF EXISTS BI4_MESSAGE_COUNT;


/* index_step: bi4__002 */
/* access_mode: schema */
CREATE REL TABLE IF NOT EXISTS BI4_MESSAGE_COUNT(
  FROM FORUM TO PERSON,
  messageCount INT64
);


/* index_step: bi4__003 */
/* access_mode: update */
FILL BI4_MESSAGE_COUNT() FROM (
  MATCH
    (forum:FORUM)-[:CONTAINEROF]->(post:POST)<-[:ROOT_POST]-
    (message:COMMENT:POST)-[:HASCREATOR]->(person:PERSON)
  RETURN forum.id, person.id, count(DISTINCT message)
);