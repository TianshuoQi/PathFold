# Hetionet enumeration input: 26 queries

Each query counts 3 executions in the input history, 78 in total; these are benchmark execution counts. The Cypher below is identical to the text of the machine input.

All queries return `COUNT(*)`, the number of path matches. Relationships stay undirected, and the clause boundaries of multiple MATCH clauses are kept.

Abbreviations: C=Compound, G=Gene, D=Disease, A=Anatomy, SE=SideEffect, PC=PharmacologicClass, BP=BiologicalProcess, PW=Pathway, S=Symptom.

| Query | Hops | Executions | Path |
|---|---:|---:|---|
| [2-01-CbGaD](#q-2-01-cbgad) | 2 | 3 | `C —BINDS_CbG— G —ASSOCIATES_DaG— D` |
| [2-02-CdGuD](#q-2-02-cdgud) | 2 | 3 | `C —DOWNREGULATES_CdG— G —UPREGULATES_DuG— D` |
| [2-03-CrCtD](#q-2-03-crctd) | 2 | 3 | `C —RESEMBLES_CrC— C —TREATS_CtD— D` |
| [2-04-CtDrD](#q-2-04-ctdrd) | 2 | 3 | `C —TREATS_CtD— D —RESEMBLES_DrD— D` |
| [2-05-CuGdD](#q-2-05-cugdd) | 2 | 3 | `C —UPREGULATES_CuG— G —DOWNREGULATES_DdG— D` |
| [3-01-CbGbCtD](#q-3-01-cbgbctd) | 3 | 3 | `C —BINDS_CbG— G —BINDS_CbG— C —TREATS_CtD— D` |
| [3-02-CbGeAlD](#q-3-02-cbgeald) | 3 | 3 | `C —BINDS_CbG— G —EXPRESSES_AeG— A —LOCALIZES_DlA— D` |
| [3-03-CbGiGaD](#q-3-03-cbgigad) | 3 | 3 | `C —BINDS_CbG— G —INTERACTS_GiG— G —ASSOCIATES_DaG— D` |
| [3-04-CcSEcCtD](#q-3-04-ccsecctd) | 3 | 3 | `C —CAUSES_CcSE— SE —CAUSES_CcSE— C —TREATS_CtD— D` |
| [3-05-CdGdCtD](#q-3-05-cdgdctd) | 3 | 3 | `C —DOWNREGULATES_CdG— G —DOWNREGULATES_CdG— C —TREATS_CtD— D` |
| [3-06-CdGuCtD](#q-3-06-cdguctd) | 3 | 3 | `C —DOWNREGULATES_CdG— G —UPREGULATES_CuG— C —TREATS_CtD— D` |
| [3-07-CiPCiCtD](#q-3-07-cipcictd) | 3 | 3 | `C —INCLUDES_PCiC— PC —INCLUDES_PCiC— C —TREATS_CtD— D` |
| [3-08-CpDpCtD](#q-3-08-cpdpctd) | 3 | 3 | `C —PALLIATES_CpD— D —PALLIATES_CpD— C —TREATS_CtD— D` |
| [3-09-CrCrCtD](#q-3-09-crcrctd) | 3 | 3 | `C —RESEMBLES_CrC— C —RESEMBLES_CrC— C —TREATS_CtD— D` |
| [3-10-CrCbGaD](#q-3-10-crcbgad) | 3 | 3 | `C —RESEMBLES_CrC— C —BINDS_CbG— G —ASSOCIATES_DaG— D` |
| [3-11-CtDdGdD](#q-3-11-ctddgdd) | 3 | 3 | `C —TREATS_CtD— D —DOWNREGULATES_DdG— G —DOWNREGULATES_DdG— D` |
| [3-12-CtDdGuD](#q-3-12-ctddgud) | 3 | 3 | `C —TREATS_CtD— D —DOWNREGULATES_DdG— G —UPREGULATES_DuG— D` |
| [3-13-CtDlAlD](#q-3-13-ctdlald) | 3 | 3 | `C —TREATS_CtD— D —LOCALIZES_DlA— A —LOCALIZES_DlA— D` |
| [3-14-CtDpSpD](#q-3-14-ctdpspd) | 3 | 3 | `C —TREATS_CtD— D —PRESENTS_DpS— S —PRESENTS_DpS— D` |
| [3-15-CtDuGdD](#q-3-15-ctdugdd) | 3 | 3 | `C —TREATS_CtD— D —UPREGULATES_DuG— G —DOWNREGULATES_DdG— D` |
| [3-16-CtDuGuD](#q-3-16-ctdugud) | 3 | 3 | `C —TREATS_CtD— D —UPREGULATES_DuG— G —UPREGULATES_DuG— D` |
| [3-17-CuGdCtD](#q-3-17-cugdctd) | 3 | 3 | `C —UPREGULATES_CuG— G —DOWNREGULATES_CdG— C —TREATS_CtD— D` |
| [3-18-CuGuCtD](#q-3-18-cuguctd) | 3 | 3 | `C —UPREGULATES_CuG— G —UPREGULATES_CuG— C —TREATS_CtD— D` |
| [4-01-CbGiGiGaD](#q-4-01-cbgigigad) | 4 | 3 | `C —BINDS_CbG— G —INTERACTS_GiG— G —INTERACTS_GiG— G —ASSOCIATES_DaG— D` |
| [4-02-CbGpBPpGaD](#q-4-02-cbgpbppgad) | 4 | 3 | `C —BINDS_CbG— G —PARTICIPATES_GpBP— BP —PARTICIPATES_GpBP— G —ASSOCIATES_DaG— D` |
| [4-03-CbGpPWpGaD](#q-4-03-cbgppwpgad) | 4 | 3 | `C —BINDS_CbG— G —PARTICIPATES_GpPW— PW —PARTICIPATES_GpPW— G —ASSOCIATES_DaG— D` |

## Q 2-01-CbGaD

Path: `C —BINDS_CbG— G —ASSOCIATES_DaG— D`. Executions: 3.

```cypher
MATCH (c:Compound)-[:BINDS_CbG]-(g:Gene)
MATCH (g)-[:ASSOCIATES_DaG]-(d:Disease)
RETURN count(*) AS count
```

## Q 2-02-CdGuD

Path: `C —DOWNREGULATES_CdG— G —UPREGULATES_DuG— D`. Executions: 3.

```cypher
MATCH (c:Compound)-[:DOWNREGULATES_CdG]-(g:Gene)
MATCH (g)-[:UPREGULATES_DuG]-(d:Disease)
RETURN count(*) AS count
```

## Q 2-03-CrCtD

Path: `C —RESEMBLES_CrC— C —TREATS_CtD— D`. Executions: 3.

```cypher
MATCH (c1:Compound)-[:RESEMBLES_CrC]-(c2:Compound)
MATCH (c2)-[:TREATS_CtD]-(d:Disease)
RETURN count(*) AS count
```

## Q 2-04-CtDrD

Path: `C —TREATS_CtD— D —RESEMBLES_DrD— D`. Executions: 3.

```cypher
MATCH (c:Compound)-[:TREATS_CtD]-(d1:Disease)
MATCH (d1)-[:RESEMBLES_DrD]-(d2:Disease)
RETURN count(*) AS count
```

## Q 2-05-CuGdD

Path: `C —UPREGULATES_CuG— G —DOWNREGULATES_DdG— D`. Executions: 3.

```cypher
MATCH (c:Compound)-[:UPREGULATES_CuG]-(g:Gene)
MATCH (g)-[:DOWNREGULATES_DdG]-(d:Disease)
RETURN count(*) AS count
```

## Q 3-01-CbGbCtD

Path: `C —BINDS_CbG— G —BINDS_CbG— C —TREATS_CtD— D`. Executions: 3.

```cypher
MATCH (c1:Compound)-[:BINDS_CbG]-(g:Gene)
MATCH (g)-[:BINDS_CbG]-(c2:Compound)
MATCH (c2)-[:TREATS_CtD]-(d:Disease)
RETURN count(*) AS count
```

## Q 3-02-CbGeAlD

Path: `C —BINDS_CbG— G —EXPRESSES_AeG— A —LOCALIZES_DlA— D`. Executions: 3.

```cypher
MATCH (c:Compound)-[:BINDS_CbG]-(g:Gene)
MATCH (g)-[:EXPRESSES_AeG]-(a:Anatomy)
MATCH (a)-[:LOCALIZES_DlA]-(d:Disease)
RETURN count(*) AS count
```

## Q 3-03-CbGiGaD

Path: `C —BINDS_CbG— G —INTERACTS_GiG— G —ASSOCIATES_DaG— D`. Executions: 3.

```cypher
MATCH (c:Compound)-[:BINDS_CbG]-(g1:Gene)
MATCH (g1)-[:INTERACTS_GiG]-(g2:Gene)
MATCH (g2)-[:ASSOCIATES_DaG]-(d:Disease)
RETURN count(*) AS count
```

## Q 3-04-CcSEcCtD

Path: `C —CAUSES_CcSE— SE —CAUSES_CcSE— C —TREATS_CtD— D`. Executions: 3.

```cypher
MATCH (c1:Compound)-[:CAUSES_CcSE]-(se:SideEffect)
MATCH (se)-[:CAUSES_CcSE]-(c2:Compound)
MATCH (c2)-[:TREATS_CtD]-(d:Disease)
RETURN count(*) AS count
```

## Q 3-05-CdGdCtD

Path: `C —DOWNREGULATES_CdG— G —DOWNREGULATES_CdG— C —TREATS_CtD— D`. Executions: 3.

```cypher
MATCH (c1:Compound)-[:DOWNREGULATES_CdG]-(g:Gene)
MATCH (g)-[:DOWNREGULATES_CdG]-(c2:Compound)
MATCH (c2)-[:TREATS_CtD]-(d:Disease)
RETURN count(*) AS count
```

## Q 3-06-CdGuCtD

Path: `C —DOWNREGULATES_CdG— G —UPREGULATES_CuG— C —TREATS_CtD— D`. Executions: 3.

```cypher
MATCH (c1:Compound)-[:DOWNREGULATES_CdG]-(g:Gene)
MATCH (g)-[:UPREGULATES_CuG]-(c2:Compound)
MATCH (c2)-[:TREATS_CtD]-(d:Disease)
RETURN count(*) AS count
```

## Q 3-07-CiPCiCtD

Path: `C —INCLUDES_PCiC— PC —INCLUDES_PCiC— C —TREATS_CtD— D`. Executions: 3.

```cypher
MATCH (c1:Compound)-[:INCLUDES_PCiC]-(pc:PharmacologicClass)
MATCH (pc)-[:INCLUDES_PCiC]-(c2:Compound)
MATCH (c2)-[:TREATS_CtD]-(d:Disease)
RETURN count(*) AS count
```

## Q 3-08-CpDpCtD

Path: `C —PALLIATES_CpD— D —PALLIATES_CpD— C —TREATS_CtD— D`. Executions: 3.

```cypher
MATCH (c1:Compound)-[:PALLIATES_CpD]-(d1:Disease)
MATCH (d1)-[:PALLIATES_CpD]-(c2:Compound)
MATCH (c2)-[:TREATS_CtD]-(d2:Disease)
RETURN count(*) AS count
```

## Q 3-09-CrCrCtD

Path: `C —RESEMBLES_CrC— C —RESEMBLES_CrC— C —TREATS_CtD— D`. Executions: 3.

```cypher
MATCH (c1:Compound)-[:RESEMBLES_CrC]-(c2:Compound)
MATCH (c2)-[:RESEMBLES_CrC]-(c3:Compound)
MATCH (c3)-[:TREATS_CtD]-(d:Disease)
RETURN count(*) AS count
```

## Q 3-10-CrCbGaD

Path: `C —RESEMBLES_CrC— C —BINDS_CbG— G —ASSOCIATES_DaG— D`. Executions: 3.

```cypher
MATCH (c1:Compound)-[:RESEMBLES_CrC]-(c2:Compound)
MATCH (c2)-[:BINDS_CbG]-(g:Gene)
MATCH (g)-[:ASSOCIATES_DaG]-(d:Disease)
RETURN count(*) AS count
```

## Q 3-11-CtDdGdD

Path: `C —TREATS_CtD— D —DOWNREGULATES_DdG— G —DOWNREGULATES_DdG— D`. Executions: 3.

```cypher
MATCH (c:Compound)-[:TREATS_CtD]-(d1:Disease)
MATCH (d1)-[:DOWNREGULATES_DdG]-(g:Gene)
MATCH (g)-[:DOWNREGULATES_DdG]-(d2:Disease)
RETURN count(*) AS count
```

## Q 3-12-CtDdGuD

Path: `C —TREATS_CtD— D —DOWNREGULATES_DdG— G —UPREGULATES_DuG— D`. Executions: 3.

```cypher
MATCH (c:Compound)-[:TREATS_CtD]-(d1:Disease)
MATCH (d1)-[:DOWNREGULATES_DdG]-(g:Gene)
MATCH (g)-[:UPREGULATES_DuG]-(d2:Disease)
RETURN count(*) AS count
```

## Q 3-13-CtDlAlD

Path: `C —TREATS_CtD— D —LOCALIZES_DlA— A —LOCALIZES_DlA— D`. Executions: 3.

```cypher
MATCH (c:Compound)-[:TREATS_CtD]-(d1:Disease)
MATCH (d1)-[:LOCALIZES_DlA]-(a:Anatomy)
MATCH (a)-[:LOCALIZES_DlA]-(d2:Disease)
RETURN count(*) AS count
```

## Q 3-14-CtDpSpD

Path: `C —TREATS_CtD— D —PRESENTS_DpS— S —PRESENTS_DpS— D`. Executions: 3.

```cypher
MATCH (c:Compound)-[:TREATS_CtD]-(d1:Disease)
MATCH (d1)-[:PRESENTS_DpS]-(s:Symptom)
MATCH (s)-[:PRESENTS_DpS]-(d2:Disease)
RETURN count(*) AS count
```

## Q 3-15-CtDuGdD

Path: `C —TREATS_CtD— D —UPREGULATES_DuG— G —DOWNREGULATES_DdG— D`. Executions: 3.

```cypher
MATCH (c:Compound)-[:TREATS_CtD]-(d1:Disease)
MATCH (d1)-[:UPREGULATES_DuG]-(g:Gene)
MATCH (g)-[:DOWNREGULATES_DdG]-(d2:Disease)
RETURN count(*) AS count
```

## Q 3-16-CtDuGuD

Path: `C —TREATS_CtD— D —UPREGULATES_DuG— G —UPREGULATES_DuG— D`. Executions: 3.

```cypher
MATCH (c:Compound)-[:TREATS_CtD]-(d1:Disease)
MATCH (d1)-[:UPREGULATES_DuG]-(g:Gene)
MATCH (g)-[:UPREGULATES_DuG]-(d2:Disease)
RETURN count(*) AS count
```

## Q 3-17-CuGdCtD

Path: `C —UPREGULATES_CuG— G —DOWNREGULATES_CdG— C —TREATS_CtD— D`. Executions: 3.

```cypher
MATCH (c1:Compound)-[:UPREGULATES_CuG]-(g:Gene)
MATCH (g)-[:DOWNREGULATES_CdG]-(c2:Compound)
MATCH (c2)-[:TREATS_CtD]-(d:Disease)
RETURN count(*) AS count
```

## Q 3-18-CuGuCtD

Path: `C —UPREGULATES_CuG— G —UPREGULATES_CuG— C —TREATS_CtD— D`. Executions: 3.

```cypher
MATCH (c1:Compound)-[:UPREGULATES_CuG]-(g:Gene)
MATCH (g)-[:UPREGULATES_CuG]-(c2:Compound)
MATCH (c2)-[:TREATS_CtD]-(d:Disease)
RETURN count(*) AS count
```

## Q 4-01-CbGiGiGaD

Path: `C —BINDS_CbG— G —INTERACTS_GiG— G —INTERACTS_GiG— G —ASSOCIATES_DaG— D`. Executions: 3.

```cypher
MATCH (c:Compound)-[:BINDS_CbG]-(g1:Gene)
MATCH (g1)-[:INTERACTS_GiG]-(g2:Gene)
MATCH (g2)-[:INTERACTS_GiG]-(g3:Gene)
MATCH (g3)-[:ASSOCIATES_DaG]-(d:Disease)
RETURN count(*) AS count
```

## Q 4-02-CbGpBPpGaD

Path: `C —BINDS_CbG— G —PARTICIPATES_GpBP— BP —PARTICIPATES_GpBP— G —ASSOCIATES_DaG— D`. Executions: 3.

```cypher
MATCH (c:Compound)-[:BINDS_CbG]-(g1:Gene)
MATCH (g1)-[:PARTICIPATES_GpBP]-(bp:BiologicalProcess)
MATCH (bp)-[:PARTICIPATES_GpBP]-(g2:Gene)
MATCH (g2)-[:ASSOCIATES_DaG]-(d:Disease)
RETURN count(*) AS count
```

## Q 4-03-CbGpPWpGaD

Path: `C —BINDS_CbG— G —PARTICIPATES_GpPW— PW —PARTICIPATES_GpPW— G —ASSOCIATES_DaG— D`. Executions: 3.

```cypher
MATCH (c:Compound)-[:BINDS_CbG]-(g1:Gene)
MATCH (g1)-[:PARTICIPATES_GpPW]-(pw:Pathway)
MATCH (pw)-[:PARTICIPATES_GpPW]-(g2:Gene)
MATCH (g2)-[:ASSOCIATES_DaG]-(d:Disease)
RETURN count(*) AS count
```

The historical text version is not verified: the query text comes from the baseline snapshot saved by this enumeration; the SHA-256 in the files pins this snapshot and does not prove that it equals the text version at historical execution time.
