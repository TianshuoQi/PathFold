MATCH (c2:Compound)-[cico_r1:TREATS_CtD]-(d:Disease) WHERE (c2.het_includes_pcic_includes_pcic_from_compound_count > 0) RETURN sum(c2.het_includes_pcic_includes_pcic_from_compound_count) AS `count`;
