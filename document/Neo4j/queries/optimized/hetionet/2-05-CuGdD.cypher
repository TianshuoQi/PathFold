MATCH (g:Gene)-[cico_r1:DOWNREGULATES_DdG]-(d:Disease) WHERE (g.het_upregulates_cug_from_compound_count > 0) RETURN sum(g.het_upregulates_cug_from_compound_count) AS `count`;
