#!/usr/bin/env bash
set -euo pipefail

if [[ $# -lt 5 ]]; then
    echo "Usage: $0 {bi|lsqb} OUTPUT DATABASE SELECTION_DIR NATIVE_LIMITS_INPUT [CPU]" >&2
    exit 2
fi

scripts=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
python=${PYTHON:-python3}
cpu=${6:-$("$python" -c 'import os; print(min(os.sched_getaffinity(0)))')}
: "${SF1_ENGINE:?Set SF1_ENGINE to the directory built from the release PathFold engine}"
export PYTHONDONTWRITEBYTECODE=1 SF1_RUNS=3 SF1_WARMUP=1 OMP_NUM_THREADS=1
exec taskset -c "$cpu" "$python" "$scripts/sf1_measure_lab.py" "$1" "$2" 0 1 \
    --database "$3" --selection "$4" --limits "$5" --engine "$SF1_ENGINE"
