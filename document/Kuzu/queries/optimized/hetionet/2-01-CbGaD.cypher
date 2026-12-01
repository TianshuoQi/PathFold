MATCH (g:Gene)-[cico_r1:ASSOCIATES_DaG]-(d:Disease) WHERE (g.het_binds_cbg_from_compound_count > 0) RETURN COALESCE(CAST(sum(g.het_binds_cbg_from_compound_count) AS INT64), 0) AS `count`;
