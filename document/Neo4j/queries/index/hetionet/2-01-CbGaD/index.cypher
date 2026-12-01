// Shared longest proper prefix: BINDS_CbG.
MATCH (g:Gene)
REMOVE g.het_binds_cbg_from_compound_count;
MATCH (c:Compound)-[:BINDS_CbG]-(g:Gene)
WITH g, count(*) AS prefixCount
SET g.het_binds_cbg_from_compound_count = prefixCount;

// Range index on the stored count: queries seek the genes with a count (> 0).
CREATE RANGE INDEX het_gene_binds_cbg_count IF NOT EXISTS FOR (n:Gene) ON (n.het_binds_cbg_from_compound_count);
CALL db.awaitIndexes(3600);
