MATCH (g:Gene)-[cico_r1:UPREGULATES_DuG]-(d:Disease) WHERE (g.het_downregulates_cdg_from_compound_count > 0) RETURN sum(g.het_downregulates_cdg_from_compound_count) AS `count`;
