// Shared longest proper prefix: RESEMBLES_CrC -> BINDS_CbG.
MATCH (g:Gene)
REMOVE g.het_resembles_crc_binds_cbg_from_compound_count;
MATCH (c1:Compound)-[:RESEMBLES_CrC]-(c2:Compound)
MATCH (c2:Compound)-[:BINDS_CbG]-(g:Gene)
WITH g, count(*) AS prefixCount
SET g.het_resembles_crc_binds_cbg_from_compound_count = prefixCount;

// Range index on the stored count: queries seek the genes with a count (> 0).
CREATE RANGE INDEX het_gene_resembles_crc_binds_cbg_count IF NOT EXISTS FOR (n:Gene) ON (n.het_resembles_crc_binds_cbg_from_compound_count);
CALL db.awaitIndexes(3600);
