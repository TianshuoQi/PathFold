MATCH (g:Gene)-[cico_r1:ASSOCIATES_DaG]-(d:Disease) WHERE (g.het_resembles_crc_binds_cbg_from_compound_count > 0) RETURN sum(g.het_resembles_crc_binds_cbg_from_compound_count) AS `count`
