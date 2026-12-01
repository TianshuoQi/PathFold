// Match the Neo4j/Kuzu boundary: only the Forum suffix is materialized.
ALTER TABLE Forum ADD IF NOT EXISTS lsqb_q1_path_count int64 DEFAULT 0;
// Keep the full Forum suffix in rewrite metadata so COUNT(*) consumes
// the complete suffix multiplicity in one aggregate replacement.
FILL Forum(lsqb_q1_path_count) FROM (
  MATCH (forum:Forum)-[:Forum_containerOf_Post]->(:Post)
        <-[:Comment_replyOf_Post]-(:Comment)-[:Comment_hasTag_Tag]->(:Tag)
        -[:Tag_hasType_TagClass]->(:TagClass)
  RETURN forum.ForumId, count(*) AS path_count
);
