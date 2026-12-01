MATCH (c2:Compound)-[cico_r1:TREATS_CtD]-(d2:Disease) WHERE (c2.het_palliates_cpd_palliates_cpd_from_compound_count > 0) RETURN sum(c2.het_palliates_cpd_palliates_cpd_from_compound_count) AS `count`;
