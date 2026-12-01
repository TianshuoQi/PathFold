MATCH (g:Gene)-[cico_r1:DOWNREGULATES_DdG]-(d2:Disease) WHERE (g.het_treats_ctd_upregulates_dug_from_compound_count > 0) RETURN sum(g.het_treats_ctd_upregulates_dug_from_compound_count) AS `count`;
