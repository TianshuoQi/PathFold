MATCH (c3:Compound)-[cico_r1:TREATS_CtD]-(d:Disease) WHERE (c3.het_resembles_crc_resembles_crc_from_compound_count > 0) RETURN sum(c3.het_resembles_crc_resembles_crc_from_compound_count) AS `count`;
