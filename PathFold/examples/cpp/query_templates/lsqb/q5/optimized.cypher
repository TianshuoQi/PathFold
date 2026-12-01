MATCH (:Post:Comment)-[idx:q5_index]->(:Tag)
RETURN sum(idx.q5_count) AS count;
