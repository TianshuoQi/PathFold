MATCH (a:Anatomy)-[cico_r1:LOCALIZES_DlA]-(d2:Disease) WHERE (a.het_treats_ctd_localizes_dla_from_compound_count > 0) RETURN sum(a.het_treats_ctd_localizes_dla_from_compound_count) AS `count`;
