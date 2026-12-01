MATCH (tag1:Tag)-[q8_tag_pair_index:q8_tag_pair_index]->(tag2:Tag) WITH COALESCE(sum(q8_tag_pair_index.pathCount), 0) AS cico_h0 MATCH (d:Person) WITH cico_h0 LIMIT 1 RETURN cico_h0 AS `count`;
