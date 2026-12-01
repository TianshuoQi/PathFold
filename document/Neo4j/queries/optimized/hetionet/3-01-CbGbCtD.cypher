MATCH (c2:Compound)-[cico_r1:TREATS_CtD]-(d:Disease) WHERE (c2.het_binds_cbg_binds_cbg_from_compound_count > 0) RETURN sum(c2.het_binds_cbg_binds_cbg_from_compound_count) AS `count`;
