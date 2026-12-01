MATCH (c2:Compound)-[cico_r1:TREATS_CtD]-(d:Disease) WHERE (c2.het_resembles_crc_from_compound_count > 0) RETURN COALESCE(CAST(sum(c2.het_resembles_crc_from_compound_count) AS INT64), 0) AS `count`;
