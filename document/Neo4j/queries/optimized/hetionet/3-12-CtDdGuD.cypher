MATCH (g:Gene)-[cico_r1:UPREGULATES_DuG]-(d2:Disease) WHERE (g.het_treats_ctd_downregulates_ddg_from_compound_count > 0) RETURN sum(g.het_treats_ctd_downregulates_ddg_from_compound_count) AS `count`;
