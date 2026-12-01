#!/usr/bin/env bash

set -euo pipefail

SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
JOBS_COUNT=${1:-${JOBS:-$(nproc)}}
DATA_DIR=${2:-"$PWD"}

if [[ ! "$JOBS_COUNT" =~ ^[1-9][0-9]*$ ]]; then
  echo "parallelism must be a positive integer: $JOBS_COUNT" >&2
  exit 2
fi
if [[ ! -f "$SCRIPT_DIR/reorder.sh" ]]; then
  echo "missing reorder command list: $SCRIPT_DIR/reorder.sh" >&2
  exit 1
fi
if [[ ! -f "$SCRIPT_DIR/reorder_columns.py" ]]; then
  echo "missing reorder implementation: $SCRIPT_DIR/reorder_columns.py" >&2
  exit 1
fi
if [[ ! -d "$DATA_DIR" ]]; then
  echo "dynamic data directory does not exist: $DATA_DIR" >&2
  exit 1
fi
DATA_DIR=$(cd -- "$DATA_DIR" && pwd)

mapfile -t commands < <(
  sed -e '/^[[:space:]]*$/d' -e '/^[[:space:]]*#/d' "$SCRIPT_DIR/reorder.sh"
)
if [[ "${#commands[@]}" -eq 0 ]]; then
  echo "no reorder commands found in $SCRIPT_DIR/reorder.sh" >&2
  exit 1
fi

printf 'reorder_jobs=%d commands=%d\n' "$JOBS_COUNT" "${#commands[@]}"
printf '%s\0' "${commands[@]}" |
  xargs -0 -n 1 -P "$JOBS_COUNT" bash -c '
    set -euo pipefail
    tools_dir=$1
    data_dir=$2
    command_line=$3
    read -r interpreter implementation input_dir column_order extra <<<"$command_line"
    if [[ "$interpreter" != "python3" ||
          "$implementation" != "./reorder_columns.py" ||
          -z "$input_dir" ||
          -z "$column_order" ||
          -n "${extra:-}" ]]; then
      echo "unsupported reorder command: $command_line" >&2
      exit 1
    fi
    python3 "$tools_dir/reorder_columns.py" \
      "$data_dir/$input_dir" "$column_order"
  ' _ "$SCRIPT_DIR" "$DATA_DIR"
printf 'reorder_complete=%d\n' "${#commands[@]}"
