ALTER TABLE Forum ADD lsqb_q1_path_count INT64 DEFAULT 0;
MATCH (forum:Forum)-[:Forum_containerOf_Post]->(:Post)
      <-[:Comment_replyOf_Post]-(:Comment)
      -[:Comment_hasTag_Tag]->(:Tag)
      -[:Tag_hasType_TagClass]->(:TagClass)
WITH forum, count(*) AS pathCount
SET forum.lsqb_q1_path_count = pathCount;
