ALTER TABLE PERSON ADD IF NOT EXISTS countryName STRING DEFAULT '';
FILL PERSON(countryName) FROM (
MATCH (country:PLACE)<-[:ISPARTOF]-(:PLACE)<-[:ISLOCATEDIN]-(person:PERSON)
RETURN person.id, country.name);
DROP TABLE IF EXISTS ROOT_POST;
CREATE REL TABLE IF NOT EXISTS ROOT_POST(from Comment to Post, from Post to Post);
FILL ROOT_POST() FROM (
MATCH (post:Post)<-[e:REPLYOF*0..4294967295]-(message:COMMENT:POST)
RETURN DISTINCT message.id, post.id);



ALTER TABLE COMMENT ADD IF NOT EXISTS likeCount INT64 DEFAULT 0;
ALTER TABLE POST ADD IF NOT EXISTS likeCount INT64 DEFAULT 0;
ALTER TABLE COMMENT ADD IF NOT EXISTS replyCount INT64 DEFAULT 0;
ALTER TABLE POST ADD IF NOT EXISTS replyCount INT64 DEFAULT 0;
FILL COMMENT(likeCount) FROM (
MATCH (message:COMMENT)<-[:LIKES]-(liker:PERSON)
RETURN message.id, count(liker));
FILL POST(likeCount) FROM (
MATCH (message:POST)<-[:LIKES]-(liker:PERSON)
RETURN message.id, count(liker));
FILL COMMENT(replyCount) FROM (
MATCH (message:COMMENT)<-[:REPLYOF]-(reply:COMMENT)
RETURN message.id, count(reply));
FILL POST(replyCount) FROM (
MATCH (message:POST)<-[:REPLYOF]-(reply:COMMENT)
RETURN message.id, count(reply));

ALTER TABLE PERSON ADD IF NOT EXISTS likeCount INT64;
FILL PERSON(likeCount) FROM (
MATCH (person2)<-[:HASCREATOR]-(message2:COMMENT:POST)<-[like:LIKES]-(person3:Person)
RETURN person2.id, count(person3));

ALTER TABLE KNOWS ADD IF NOT EXISTS bi14_case1_fwd INT64 DEFAULT 0;
ALTER TABLE KNOWS ADD IF NOT EXISTS bi14_case1_rev INT64 DEFAULT 0;
ALTER TABLE KNOWS ADD IF NOT EXISTS bi14_case2_fwd INT64 DEFAULT 0;
ALTER TABLE KNOWS ADD IF NOT EXISTS bi14_case2_rev INT64 DEFAULT 0;
ALTER TABLE KNOWS ADD IF NOT EXISTS bi14_case3_fwd INT64 DEFAULT 0;
ALTER TABLE KNOWS ADD IF NOT EXISTS bi14_case3_rev INT64 DEFAULT 0;
ALTER TABLE KNOWS ADD IF NOT EXISTS bi14_case4_fwd INT64 DEFAULT 0;
ALTER TABLE KNOWS ADD IF NOT EXISTS bi14_case4_rev INT64 DEFAULT 0;
FILL KNOWS(bi14_case1_fwd) FROM (
MATCH (pA:PERSON)-[knows:KNOWS]->(pB:PERSON)
WITH pA, pB
MATCH (pA)<-[:HASCREATOR]-(c:COMMENT)-[:REPLYOF]->(:COMMENT:POST)-[:HASCREATOR]->(pB)
RETURN pA.id, pB.id, count(c) AS cnt);
FILL KNOWS(bi14_case1_rev) FROM (
MATCH (pA:PERSON)-[knows:KNOWS]->(pB:PERSON)
WITH pA, pB
MATCH (pB)<-[:HASCREATOR]-(c:COMMENT)-[:REPLYOF]->(:COMMENT:POST)-[:HASCREATOR]->(pA)
RETURN pA.id, pB.id, count(c) AS cnt);
FILL KNOWS(bi14_case2_fwd) FROM (
MATCH (pA:PERSON)-[knows:KNOWS]->(pB:PERSON)
WITH pA, pB
MATCH (pA)<-[:HASCREATOR]-(m:COMMENT:POST)<-[:REPLYOF]-(:COMMENT)-[:HASCREATOR]->(pB)
RETURN pA.id, pB.id, count(m) AS cnt);
FILL KNOWS(bi14_case2_rev) FROM (
MATCH (pA:PERSON)-[knows:KNOWS]->(pB:PERSON)
WITH pA, pB
MATCH (pB)<-[:HASCREATOR]-(m:COMMENT:POST)<-[:REPLYOF]-(:COMMENT)-[:HASCREATOR]->(pA)
RETURN pA.id, pB.id, count(m) AS cnt);
FILL KNOWS(bi14_case3_fwd) FROM (
MATCH (pA:PERSON)-[knows:KNOWS]->(pB:PERSON)
WITH pA, pB
MATCH (pA)-[:LIKES]->(m:COMMENT:POST)-[:HASCREATOR]->(pB)
RETURN pA.id, pB.id, count(m) AS cnt);
FILL KNOWS(bi14_case3_rev) FROM (
MATCH (pA:PERSON)-[knows:KNOWS]->(pB:PERSON)
WITH pA, pB
MATCH (pB)-[:LIKES]->(m:COMMENT:POST)-[:HASCREATOR]->(pA)
RETURN pA.id, pB.id, count(m) AS cnt);
FILL KNOWS(bi14_case4_fwd) FROM (
MATCH (pA:PERSON)-[knows:KNOWS]->(pB:PERSON)
WITH pA, pB
MATCH (pA)<-[:HASCREATOR]-(m:COMMENT:POST)<-[:LIKES]-(pB)
RETURN pA.id, pB.id, count(m) AS cnt);
FILL KNOWS(bi14_case4_rev) FROM (
MATCH (pA:PERSON)-[knows:KNOWS]->(pB:PERSON)
WITH pA, pB
MATCH (pB)<-[:HASCREATOR]-(m:COMMENT:POST)<-[:LIKES]-(pA)
RETURN pA.id, pB.id, count(m) AS cnt);

ALTER TABLE KNOWS ADD IF NOT EXISTS weight DOUBLE DEFAULT 1.0;
FILL KNOWS(weight) FROM (
  MATCH (pA:PERSON)-[knows:KNOWS]->(pB:PERSON)
  WITH pA, pB
  MATCH (pA)<-[:HASCREATOR]-(m1:COMMENT:POST)-[:REPLYOF]-(m2:COMMENT:POST)-[:HASCREATOR]->(pB),
        (m1)-[:REPLYOF*0..]->(p:POST)<-[:CONTAINEROF]-(forum:FORUM)
  WITH pA, pB,
      sum(CASE (label(m1) = 'POST' OR label(m2) = 'POST') WHEN TRUE THEN 1.0 ELSE 0.5 END) AS w
  RETURN pA.id, pB.id, 1.0 / (w + 1.0) AS score1);

ALTER TABLE KNOWS DROP IF EXISTS weight_bi19;
ALTER TABLE KNOWS ADD IF NOT EXISTS weight_bi19 DOUBLE DEFAULT 10000000000000.0;
FILL KNOWS(weight_bi19) FROM (
  MATCH (pA:PERSON)-[knows:KNOWS]->(pB:PERSON),
        (pA)<-[:HASCREATOR]-(m1:POST:COMMENT)-[:REPLYOF]-(m2:COMMENT:POST)-[:HASCREATOR]->(pB)
  WITH pA, pB, ROUND(40.0 - SQRT(COUNT(m1)), 0) AS score
  RETURN pA.id, pB.id, CASE WHEN score > 1.0 THEN score ELSE 1.0 END);

ALTER TABLE KNOWS DROP IF EXISTS bi20_weight;
ALTER TABLE KNOWS ADD IF NOT EXISTS bi20_weight DOUBLE DEFAULT 10000000000000.0;
FILL KNOWS(bi20_weight) FROM (
  MATCH
    (personA:PERSON)-[knows:KNOWS]->(personB:PERSON),
    (personA)-[saA:STUDYAT]->(university:ORGANISATION)<-[saB:STUDYAT]-(personB)
  WITH
    personA,
    personB,
    CASE
    WHEN saA.classYear >= saB.classYear THEN saA.classYear - saB.classYear
    ELSE saB.classYear - saA.classYear
    END AS classYearDistance
  WITH personA, personB, min(classYearDistance) + 1 AS weight
  RETURN personA.id, personB.id, cast(weight, 'DOUBLE')
);

CHECKPOINT;
