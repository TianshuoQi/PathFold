# Acquire experiment datasets

Keep downloads, extracted CSVs, database stores, and import logs outside this repository. The fixed query parameters in `parameters/` are separate from the source graph files. Use an independent imported database for each engine and scale, and copy each pristine database before building optimized indexes.

## LDBC SNB BI

Use the [LDBC SNB BI pre-generated composite-projected-fk archives](https://github.com/ldbc/ldbc_snb_bi/blob/main/snb-bi-pre-generated-data-sets.md). The supported experiment scales are SF1, SF3, SF10, and SF30. The source archive name is `bi-sf<SF>-composite-projected-fk.tar.zst`. Download the corresponding [checksum archive](https://datasets.ldbcouncil.org/bi-pre-audit/bi-composite-projected-fk-md5sums.tar.zst) and verify the extracted files against its SF-specific checksum list before import. For example, at SF1:

```bash
mkdir -p /path/to/data/bi/sf1
curl -fL https://datasets.ldbcouncil.org/bi-pre-audit/bi-sf1-composite-projected-fk.tar.zst \
  -o /path/to/data/bi/sf1/source.tar.zst
tar --use-compress-program=unzstd -xf /path/to/data/bi/sf1/source.tar.zst \
  -C /path/to/data/bi/sf1
```

Point the importers at the extracted `graphs/csv/bi/composite-projected-fk/initial_snapshot` directory. It contains `static/` and `dynamic/` subdirectories with partitioned CSV files. Keep the same serializer and header layout across systems.

```bash
python3 NeuG/scripts/import/import_workload.py --workload bi-sf1 \
  --data-dir /path/to/data/bi/sf1/graphs/csv/bi/composite-projected-fk/initial_snapshot \
  --db-dir /path/to/databases/neug/bi-sf1/baseline \
  --bulk-loader /path/to/pathfold-build/tools/utils/bulk_loader -p 8
python3 Neo4j/scripts/import/import_bi.py \
  --data-dir /path/to/data/bi/sf1/graphs/csv/bi/composite-projected-fk/initial_snapshot \
  --target-dir /path/to/databases/neo4j/bi-sf1/baseline \
  --neo4j-home /path/to/neo4j --java-home /path/to/jdk
python3 Kuzu/scripts/import/import_ldbc.py bi \
  --source-dir /path/to/data/bi/sf1/graphs/csv/bi/composite-projected-fk/initial_snapshot \
  --target /path/to/databases/kuzu/bi-sf1/baseline --threads 8
```

The archive may include an outer directory named after the archive. Locate `initial_snapshot` after extraction and pass its actual absolute path. Use the corresponding `bi-sf10` NeuG workload selector for SF10. Check each importer’s `--help` for other supported scales.

## LSQB

Download the [LSQB projected-fk archive](https://ldbcouncil.org/data-sets-surf-repository/lsqb.html) for SF1 or SF10. The filenames are `social-network-sf1-projected-fk.tar.zst` and `social-network-sf10-projected-fk.tar.zst`. Extract one archive per scale and pass the flat `social-network-sf<SF>-projected-fk` directory containing one CSV per vertex or edge table, such as `Person.csv` and `Person_knows_Person.csv`.

```bash
mkdir -p /path/to/data/lsqb
curl -fL https://datasets.ldbcouncil.org/lsqb/social-network-sf1-projected-fk.tar.zst \
  -o /path/to/data/lsqb/lsqb-sf1.tar.zst
tar --use-compress-program=unzstd -xf /path/to/data/lsqb/lsqb-sf1.tar.zst \
  -C /path/to/data/lsqb
python3 NeuG/scripts/import/import_workload.py --workload lsqb-sf1 \
  --data-dir /path/to/data/lsqb/social-network-sf1-projected-fk \
  --db-dir /path/to/databases/neug/lsqb-sf1/baseline \
  --bulk-loader /path/to/pathfold-build/tools/utils/bulk_loader -p 8
python3 Kuzu/scripts/import/import_mapped_sf1.py lsqb \
  --source /path/to/data/lsqb/social-network-sf1-projected-fk \
  --target /path/to/databases/kuzu/lsqb-sf1/baseline --threads 8
python3 Neo4j/scripts/import/import_lsqb.py --scale-factor 1 \
  --input-dir /path/to/data/lsqb/social-network-sf1-projected-fk \
  --target-dir /path/to/databases/neo4j/lsqb-sf1/baseline \
  --neo4j-home /path/to/neo4j --java-home /path/to/jdk
```

## FinBench

Use the [FinBench dataset downloads](https://ldbcouncil.org/benchmarks/finbench/datasets/) for SF1 or SF10. The source archives are `sf1.tar.gz` and `sf10.tar.gz`. Their `snapshot/` directory supplies the flat CSV files used by the import mappings. The repository's fixed parameters govern query selection.

```bash
mkdir -p /path/to/data/finbench/sf1
curl -fL https://datasets.ldbcouncil.org/finbench/sf1.tar.gz \
  -o /path/to/data/finbench/sf1/source.tar.gz
tar -xzf /path/to/data/finbench/sf1/source.tar.gz -C /path/to/data/finbench/sf1
python3 NeuG/scripts/import/import_workload.py --workload finbench-sf1 \
  --data-dir /path/to/data/finbench/sf1/snapshot \
  --db-dir /path/to/databases/neug/finbench-sf1/baseline \
  --bulk-loader /path/to/pathfold-build/tools/utils/bulk_loader -p 8
python3 Kuzu/scripts/import/import_mapped_sf1.py finbench \
  --source /path/to/data/finbench/sf1/snapshot \
  --target /path/to/databases/kuzu/finbench-sf1/baseline --threads 8
python3 Neo4j/scripts/import/import_finbench.py \
  --data-dir /path/to/data/finbench/sf1/snapshot \
  --target-dir /path/to/databases/neo4j/finbench-sf1/baseline \
  --neo4j-home /path/to/neo4j --java-home /path/to/jdk
```

## Hetionet

Use the [Hetionet v1.0 source](https://github.com/hetio/hetionet). Clone it with Git LFS data and check out the `v1.0.0` release. The importers require `hetnet/tsv/hetionet-v1.0-nodes.tsv`, `hetnet/tsv/hetionet-v1.0-edges.sif.gz`, `hetnet/neo4j/labels.tsv`, `hetnet/neo4j/types.tsv`, `describe/edges/metaedges.tsv`, and `describe/nodes/metanodes.tsv`. The graph has 11 node types and 24 relationship types. Keep the full graph for Hetionet experiments.

```bash
git clone https://github.com/hetio/hetionet.git /path/to/data/hetionet
git -C /path/to/data/hetionet checkout v1.0.0
git -C /path/to/data/hetionet lfs pull
python3 NeuG/scripts/import/import_hetionet.py \
  --source /path/to/data/hetionet --target /path/to/databases/neug/hetionet/baseline \
  --bulk-loader /path/to/pathfold-build/tools/utils/bulk_loader -p 8
python3 Kuzu/scripts/import/import_hetionet.py \
  --source /path/to/data/hetionet --target /path/to/databases/kuzu/hetionet/baseline \
  --threads 8
python3 Neo4j/scripts/import/import_hetionet.py \
  --source /path/to/data/hetionet --target-dir /path/to/databases/neo4j/hetionet/baseline \
  --prepared-dir /path/to/work/hetionet-prepared \
  --neo4j-home /path/to/neo4j --java-home /path/to/jdk
```

Use each importer's `--source` option with `/path/to/data/hetionet` and its explicit output and runtime options. The shared [database preparation tool](_shared/scripts/import/prepare_databases.py) checks all required source files and recorded graph counts before creating the engine stores.

TPC-H generation and CSV conversion are covered in the [Exp6 protocol](exp-6/README.md).
