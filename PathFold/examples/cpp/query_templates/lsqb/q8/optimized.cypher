MATCH (:Comment)-[idx:q8_index]->(:Tag)
RETURN sum(idx.q8_count) AS count;
