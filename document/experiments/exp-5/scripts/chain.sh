#!/usr/bin/env bash
set -euo pipefail

if [[ $# -lt 2 || $# -gt 4 ]]; then
    echo "Usage: $0 {bi|lsqb} OUTPUT_DIRECTORY [WORKERS] [SELECTION_CPU]" >&2
    exit 2
fi

scripts=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
python=${PYTHON:-python3}
dataset=$1
output=$2
workers=${3:-16}
cpu=${4:-$("$python" -c 'import os; print(min(os.sched_getaffinity(0)))')}

case "$dataset" in
    bi) budgets=4,8,16,32,64 ;;
    lsqb) budgets=1,2,4,8,16 ;;
    *) echo "Unknown workload: $dataset" >&2; exit 2 ;;
esac

export PYTHONDONTWRITEBYTECODE=1 OMP_NUM_THREADS=1
export INMEM_PRICING=perview INMEM_DUMP_COSTS=1 INMEM_DUMP_PROBLEMS=1
export INMEM_DUMP_PREPARED=1 INMEM_GREEDY_EVALS=1000
if [[ "$dataset" == lsqb ]]; then
    export INMEM_PERVIEW_CHUNK=${INMEM_PERVIEW_CHUNK:-8}
fi

"$python" "$scripts/gen-pipeline/inmem_pipeline_perbudget.py" "$dataset" "$output" "$budgets" "$workers"
taskset -c "$cpu" "$python" "$scripts/optalg/time_selection.py" \
    "$output" "$output/timing" "$cpu" --workload "$dataset"
taskset -c "$cpu" "$python" "$scripts/gen-pipeline/frq_v2.py" \
    "$output/problems" "$output/select-frq-v2" "$budgets"
