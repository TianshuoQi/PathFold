MATCH (g2:Gene)-[cico_r1:ASSOCIATES_DaG]-(d:Disease) WHERE (g2.het_binds_cbg_interacts_gig_from_compound_count > 0) RETURN sum(g2.het_binds_cbg_interacts_gig_from_compound_count) AS `count`;
