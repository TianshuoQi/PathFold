/* index_step: bi3__001 */
/* access_mode: schema */
ALTER TABLE PERSON ADD IF NOT EXISTS countryName STRING DEFAULT '';


/* index_step: bi3__002 */
/* access_mode: update */
FILL PERSON(countryName) FROM (
MATCH (country:PLACE)<-[:ISPARTOF]-(:PLACE)<-[:ISLOCATEDIN]-(person:PERSON)
RETURN person.id, country.name);


/* index_step: bi3__003 */
/* access_mode: schema */
DROP TABLE IF EXISTS ROOT_POST;


/* index_step: bi3__004 */
/* access_mode: schema */
CREATE REL TABLE IF NOT EXISTS ROOT_POST(from Comment to Post, from Post to Post);


/* index_step: bi3__005 */
/* access_mode: update */
FILL ROOT_POST() FROM (
MATCH (post:Post)<-[e:REPLYOF*0..4294967295]-(message:COMMENT:POST)
RETURN DISTINCT message.id, post.id);