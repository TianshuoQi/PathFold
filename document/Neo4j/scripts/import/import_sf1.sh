#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TARGET_BASE="${TARGET_BASE:-${PATHFOLD_DATA_ROOT:-data}/imported_data/neo4j/neo4j-5.26.28}"
NEO4J_HOME="${NEO4J_HOME:-$TARGET_BASE/tools/neo4j-community-5.26.28}"
JAVA_HOME_21="${JAVA_HOME_21:-$TARGET_BASE/tools/jdk-21.0.12+8-jre}"
HEAP_SIZE="${HEAP_SIZE:-8G}"
SCHEMA_HEAP_SIZE="${SCHEMA_HEAP_SIZE:-4G}"
SCHEMA_PAGECACHE_SIZE="${SCHEMA_PAGECACHE_SIZE:-4G}"
SCHEMA_TX_MEMORY="${SCHEMA_TX_MEMORY:-3G}"
WORKLOAD="${1:-all}"

BI_DATA_DIR="${BI_DATA_DIR:-${PATHFOLD_DATA_ROOT:-data}/datasets/ldbc-bi/bi-sf1-composite-projected-fk/graphs/csv/bi/composite-projected-fk/initial_snapshot}"
IC_DATA_DIR="${IC_DATA_DIR:-${PATHFOLD_DATA_ROOT:-data}/datasets/ldbc-ic/social_network-sf1-CsvComposite-LongDateFormatter}"
LSQB_DATA_DIR="${LSQB_DATA_DIR:-${PATHFOLD_DATA_ROOT:-data}/datasets/lsqb/social-network-sf1-projected-fk}"
FINBENCH_DATA_DIR="${FINBENCH_DATA_DIR:-${PATHFOLD_DATA_ROOT:-data}/datasets/finbench/sf1}"

if [[ ! -x "$NEO4J_HOME/bin/neo4j-admin" ]]; then
  echo "Missing neo4j-admin: $NEO4J_HOME/bin/neo4j-admin" >&2
  exit 1
fi
if [[ ! -x "$JAVA_HOME_21/bin/java" ]]; then
  echo "Missing java: $JAVA_HOME_21/bin/java" >&2
  exit 1
fi

run_bi() {
  python3 "$SCRIPT_DIR/import_bi.py" \
    --data-dir "$BI_DATA_DIR" \
    --target-dir "$TARGET_BASE/bi-sf1" \
    --neo4j-home "$NEO4J_HOME" \
    --java-home "$JAVA_HOME_21" \
    --heap-size "$HEAP_SIZE" \
    --check \
    --validate-counts
  python3 "$SCRIPT_DIR/apply_schema.py" \
    --workload bi-sf1 \
    --db-dir "$TARGET_BASE/bi-sf1" \
    --neo4j-home "$NEO4J_HOME" \
    --java-home "$JAVA_HOME_21" \
    --heap-size "$SCHEMA_HEAP_SIZE" \
    --pagecache-size "$SCHEMA_PAGECACHE_SIZE" \
    --transaction-memory "$SCHEMA_TX_MEMORY" \
    --json-output "$TARGET_BASE/bi-sf1/schema-report.json"
}

run_ic() {
  python3 "$SCRIPT_DIR/import_ic.py" \
    --scale-factor 1 \
    --input-dir "$IC_DATA_DIR" \
    --target-dir "$TARGET_BASE/ic-sf1" \
    --neo4j-home "$NEO4J_HOME" \
    --java-home "$JAVA_HOME_21" \
    --heap-size "$HEAP_SIZE" \
    --check \
    --validate-counts
}

run_lsqb() {
  python3 "$SCRIPT_DIR/import_lsqb.py" \
    --scale-factor 1 \
    --input-dir "$LSQB_DATA_DIR" \
    --target-dir "$TARGET_BASE/lsqb/sf1" \
    --neo4j-home "$NEO4J_HOME" \
    --java-home "$JAVA_HOME_21" \
    --heap-size "$HEAP_SIZE" \
    --check \
    --validate-counts
}

run_finbench() {
  python3 "$SCRIPT_DIR/import_finbench.py" \
    --data-dir "$FINBENCH_DATA_DIR" \
    --target-dir "$TARGET_BASE/finbench/sf1" \
    --neo4j-home "$NEO4J_HOME" \
    --java-home "$JAVA_HOME_21" \
    --heap-size "$HEAP_SIZE" \
    --check \
    --validate-counts \
    --cleanup-prepared
  python3 "$SCRIPT_DIR/apply_schema.py" \
    --workload finbench-sf1 \
    --db-dir "$TARGET_BASE/finbench/sf1" \
    --neo4j-home "$NEO4J_HOME" \
    --java-home "$JAVA_HOME_21" \
    --heap-size "$SCHEMA_HEAP_SIZE" \
    --pagecache-size "$SCHEMA_PAGECACHE_SIZE" \
    --transaction-memory "$SCHEMA_TX_MEMORY" \
    --json-output "$TARGET_BASE/finbench/sf1/schema-report.json"
}

case "$WORKLOAD" in
  all)
    run_bi
    run_ic
    run_lsqb
    run_finbench
    ;;
  bi|bi-sf1)
    run_bi
    ;;
  ic|ic-sf1)
    run_ic
    ;;
  lsqb|lsqb-sf1)
    run_lsqb
    ;;
  finbench|finbench-sf1)
    run_finbench
    ;;
  *)
    echo "Usage: $0 [all|bi|ic|lsqb|finbench]" >&2
    exit 2
    ;;
esac
