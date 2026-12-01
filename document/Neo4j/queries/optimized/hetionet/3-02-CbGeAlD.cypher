MATCH (a:Anatomy)-[cico_r1:LOCALIZES_DlA]-(d:Disease) WHERE (a.het_binds_cbg_expresses_aeg_from_compound_count > 0) RETURN sum(a.het_binds_cbg_expresses_aeg_from_compound_count) AS `count`;
