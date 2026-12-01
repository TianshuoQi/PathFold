MATCH ()-[q8_tag_pair_index:q8_tag_pair_index]->() RETURN sum(q8_tag_pair_index.pathCount) AS `count`;
