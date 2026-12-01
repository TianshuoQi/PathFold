# Build Kuzu and run native benchmarks

This guide builds Kuzu, imports LDBC BI/LSQB data, runs their queries, and runs LDBC SNB IC benchmark queries. Replace the example paths for your machine.

## Paths

Set these shell variables before running the commands below.

```bash
export KUZU_HOME=/path/to/kuzu
export DATA_ROOT=/path/to/datasets
export BUILD_DIR="$KUZU_HOME/build/release"
export SERIALIZED_DIR="$DATA_ROOT/serialized"
export THREADS=10
export SCRATCH_DIR=/path/to/scratch
```

```text
KUZU_HOME      Kuzu/PathFold source checkout
DATA_ROOT      Dataset root
BUILD_DIR      Release build directory
SERIALIZED_DIR Serialized Kuzu database directory
THREADS        Build and query threads
SCRATCH_DIR    Writable validation, log, and intermediate-output directory
```

## Build

Enter the Kuzu checkout.

```bash
cd "$KUZU_HOME"
```

With GCC 12+ or Clang 16+, build the Python API, shell, and benchmark executable.

```bash
cmake -B "$BUILD_DIR" \
  -DCMAKE_BUILD_TYPE=Release \
  -DBUILD_PYTHON=TRUE \
  -DBUILD_SHELL=TRUE \
  -DBUILD_BENCHMARK=TRUE \
  .

cmake --build "$BUILD_DIR" --target _kuzu --config Release --parallel "$THREADS"
cmake --build "$BUILD_DIR" --target kuzu_shell --config Release --parallel "$THREADS"
cmake --build "$BUILD_DIR" --target kuzu_benchmark --config Release --parallel "$THREADS"
```

GCC 11 may fail in `third_party/simsimd` on AVX512-FP16 instructions.

```text
attribute 'avx512fp16' argument 'target' is unknown
unknown type name '__m512h'
```

Disable Sapphire and Turin dispatch for that compiler.

```bash
cmake -B "$BUILD_DIR" \
  -DCMAKE_BUILD_TYPE=Release \
  -DBUILD_PYTHON=TRUE \
  -DBUILD_SHELL=TRUE \
  -DBUILD_BENCHMARK=TRUE \
  -DCMAKE_C_FLAGS="-DSIMSIMD_TARGET_SAPPHIRE=0 -DSIMSIMD_TARGET_TURIN=0" \
  .

cmake --build "$BUILD_DIR" --target _kuzu --config Release --parallel "$THREADS"
cmake --build "$BUILD_DIR" --target kuzu_shell --config Release --parallel "$THREADS"
cmake --build "$BUILD_DIR" --target kuzu_benchmark --config Release --parallel "$THREADS"
```

The build produces these artifacts.

```text
$KUZU_HOME/tools/python_api/build/kuzu/_kuzu*.so
$BUILD_DIR/tools/shell/kuzu
$BUILD_DIR/tools/benchmark/kuzu_benchmark
```

Check the Python API and shell.

```bash
cd "$KUZU_HOME"
python3 -c "import sys; sys.path.insert(0, 'tools/python_api/build'); import kuzu; print(kuzu.__version__)"
```

```bash
mkdir -p "$SCRATCH_DIR"
printf 'RETURN 1;\n' | "$BUILD_DIR/tools/shell/kuzu" "$SCRATCH_DIR/kuzu-smoke-db" -p "$SCRATCH_DIR"
```

## BI/LSQB CSV layout

`benchmark/lsqb/benchmark_runner.py` runs queries 1–9 from these files.

```text
benchmark/lsqb/queries/q1.cypher
...
benchmark/lsqb/queries/q9.cypher
```

It expects a flat CSV directory with one file for each vertex or edge table.

```text
Company.csv
Person.csv
Post.csv
Person_knows_Person.csv
Post_hasCreator_Person.csv
```

Point `LSQB_CSV_FLAT_DIR` at the flat CSV input.

```bash
export LSQB_CSV_FLAT_DIR="$DATA_ROOT/lsqb/social-network-sf1-projected-fk"
```

The runner resolves input under this directory pattern.

```text
$CSV_DIR/lsqb-datasets/social-network-sf<SCALE_FACTOR>-projected-fk
```

For SF1, create a matching path.

```bash
export CSV_DIR="$DATA_ROOT/lsqb"
mkdir -p "$CSV_DIR/lsqb-datasets"
ln -sfn "$LSQB_CSV_FLAT_DIR" "$CSV_DIR/lsqb-datasets/social-network-sf1-projected-fk"
```

Raw LDBC BI datagen snapshots instead contain partitioned paths such as these.

```text
initial_snapshot/dynamic/Person/part-*.csv
initial_snapshot/static/Place/part-*.csv
```

Combine or convert them to one CSV per table before using this runner. Its serializer expects the flat layout.

## Import and run BI/LSQB queries

Set the input, output, scale, and thread variables.

```bash
cd "$KUZU_HOME"

mkdir -p "$SERIALIZED_DIR"

export CSV_DIR="$DATA_ROOT/lsqb"
export SERIALIZED_DIR="$SERIALIZED_DIR"
export SCALE_FACTOR=1
export NUM_THREADS="$THREADS"
```

Run import followed by queries 1–9.

```bash
python3 benchmark/lsqb/benchmark_runner.py
```

The runner calls `benchmark/lsqb/serializer.py`, creates the schema, copies CSV data, serializes the database at `$SERIALIZED_DIR/lsqb-sf1-serialized/db.kuzu`, then runs `q1.cypher` through `q9.cypher`. It writes query results and `lsqb.log` to its configured result directory. Change `benchmark_result_dir` in that script to select another result directory. If the serialized directory's `version.txt` matches the current Kuzu version, it reuses the import.

## Import BI/LSQB without running queries

Run the serializer directly.

```bash
cd "$KUZU_HOME"

python3 benchmark/lsqb/serializer.py \
  lsqb-sf1-ku \
  "$LSQB_CSV_FLAT_DIR" \
  "$SERIALIZED_DIR/lsqb-sf1-serialized"
```

Use the Python API to run an individual query after import.

```bash
cd "$KUZU_HOME"

python3 - <<'PY'
import os
import sys

sys.path.insert(0, "tools/python_api/build")
import kuzu

serialized_dir = os.environ["SERIALIZED_DIR"]
threads = int(os.environ.get("THREADS", "1"))

db = kuzu.Database(f"{serialized_dir}/lsqb-sf1-serialized/db.kuzu")
conn = kuzu.Connection(db, num_threads=threads)

query = open("benchmark/lsqb/queries/q1.cypher", encoding="utf-8").read()
res = conn.execute(query)

while res.has_next():
    print(res.get_next())

print("compile_ms =", res.get_compiling_time())
print("execute_ms =", res.get_execution_time())
PY
```

## IC query locations

LDBC SNB IC queries are in the general benchmark tree, including these files.

```text
benchmark/queries/ldbc-sf100/ldbc_snb_ic/q35.benchmark
benchmark/queries/ldbc-sf100/ldbc_snb_ic/q36.benchmark
```

Interactive Short queries are adjacent.

```text
benchmark/queries/ldbc-sf100/ldbc_snb_is/q32.benchmark
benchmark/queries/ldbc-sf100/ldbc_snb_is/q33.benchmark
benchmark/queries/ldbc-sf100/ldbc_snb_is/q34.benchmark
```

The general runner is `benchmark/benchmark_runner.py`. It expects CSV input at `$CSV_DIR/ldbc-100/csv`, with names matching `benchmark/serialize.cypher`, for example:

```text
person_0_0.csv
forum_0_0.csv
post_0_0.csv
comment_0_0.csv
person_knows_person_0_0.csv
post_hasCreator_person_0_0.csv
```

## Import IC and run queries

Set the paths and dry-run mode.

```bash
cd "$KUZU_HOME"

mkdir -p "$SERIALIZED_DIR"

export CSV_DIR="$DATA_ROOT/ldbc"
export SERIALIZED_DIR="$SERIALIZED_DIR"
export DRY_RUN=true
```

`DRY_RUN=true` prevents the runner from requesting a `JWT_TOKEN` and benchmark server URL or attempting a result upload.

Run the LDBC SF100 benchmark.

```bash
python3 benchmark/benchmark_runner.py --dataset ldbc-sf100 --thread "$THREADS"
```

The runner imports CSV via `benchmark/serializer.py` and the Kuzu shell, serializes the database to `$SERIALIZED_DIR/ldbc-sf100-serialized/db.kz`, then runs every group under `benchmark/queries/ldbc-sf100`, including IC and Interactive Short. Logs go to the runner's configured log directory. To run only IC, call the benchmark executable directly.

```bash
"$BUILD_DIR/tools/benchmark/kuzu_benchmark" \
  --dataset="$SERIALIZED_DIR/ldbc-sf100-serialized/db.kz" \
  --benchmark="$KUZU_HOME/benchmark/queries/ldbc-sf100/ldbc_snb_ic" \
  --warmup=1 \
  --run=5 \
  --out="$SCRATCH_DIR/benchmark_logs/ldbc_snb_ic" \
  --thread="$THREADS" \
  --profile
```

## Troubleshooting

### GCC 11 fails in simsimd

Use the `-DCMAKE_C_FLAGS` setting shown above, or build with GCC 12+ or Clang 16+.

```text
-DSIMSIMD_TARGET_SAPPHIRE=0 -DSIMSIMD_TARGET_TURIN=0
```

### The shell cannot open its history file

If the shell reports this error, supply a writable history directory.

```text
failed to open the history file: ~/.kuzu/history.txt
```

```bash
"$BUILD_DIR/tools/shell/kuzu" <db-path> -p "$SCRATCH_DIR"
```

### Concurrent builds in one build directory

Build `kuzu_shell` and `kuzu_benchmark` sequentially because both write static libraries in the same build directory. Parallelize compilation within each target.

```bash
cmake --build "$BUILD_DIR" --target kuzu_shell --parallel "$THREADS"
cmake --build "$BUILD_DIR" --target kuzu_benchmark --parallel "$THREADS"
```

You can also build the default target.

```bash
cmake --build "$BUILD_DIR" --parallel "$THREADS"
```
