MATCH (s:Symptom)-[cico_r1:PRESENTS_DpS]-(d2:Disease) WHERE (s.het_treats_ctd_presents_dps_from_compound_count > 0) RETURN sum(s.het_treats_ctd_presents_dps_from_compound_count) AS `count`;
