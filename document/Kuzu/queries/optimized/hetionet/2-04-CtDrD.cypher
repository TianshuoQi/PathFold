MATCH (d1:Disease)-[cico_r1:RESEMBLES_DrD]-(d2:Disease) WHERE (d1.het_treats_ctd_from_compound_count > 0) RETURN COALESCE(CAST(sum(d1.het_treats_ctd_from_compound_count) AS INT64), 0) AS `count`;
