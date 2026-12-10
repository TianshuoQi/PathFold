# PathFold engine

This directory holds the PathFold engine: [NeuG](https://github.com/alibaba/neug) extended with
path fold indexes. It contains

- index definition (`FILL`), construction and query rewriting, in `src/compiler/fill/`;
- incremental index maintenance, in `src/transaction/fill/`;
- candidate enumeration for index selection, in `src/compiler/index/`, and the selection
  pipeline (candidate plans, pricing and budgeted selection), in `selection/`;
- the index definitions of the evaluated queries, in `tests/inc/index/`, and the correctness and
  maintenance runners built on them, in `tests/inc/`.

The scripts that run the experiments of the paper are in the experiment package of this artifact.
They use the build described here.

## Build

Requirements: Linux x86-64, GCC 11 or 12, CMake 3.20 or later, Python 3.10. The build is tested with
GCC 12.3 and CMake 3.22 on Ubuntu 22.04; GCC 16 fails on vendored third-party code. `scripts/install_deps.sh`
installs the system packages. Third-party sources are vendored under `third_party/`, with their
patches already applied, except two release tarballs that the build downloads and checks by SHA-256:
Arrow 18.0.0 and, with `BUILD_TEST`, googletest 1.13.0. Arrow in turn downloads its bundled snappy,
zstd and zlib, checked by Arrow's own checksums (`ARROW_SNAPPY_URL`, `ARROW_ZSTD_URL` and
`ARROW_ZLIB_URL` select local copies). For an offline build, pass the extracted archives with
`-DFETCHCONTENT_SOURCE_DIR_ARROW=...` and `-DFETCHCONTENT_SOURCE_DIR_GOOGLETEST=...`.

```bash
cmake -S . -B build -DCMAKE_BUILD_TYPE=Release \
      -DBUILD_TEST=ON -DBUILD_INC_TESTS=ON -DBUILD_EXECUTABLES=ON
cmake --build build -j
```

The build produces

- `build/src/libneug.so`, the engine;
- `build/tools/utils/bulk_loader`, the CSV importer;
- `build/examples/cpp/`: `query_runner`, `benchmark_index_queries`, `check_index_rewrites`,
  `estimate_index_queries` and `enumerate_bi_history`, used by the experiments;
- with `BUILD_INC_TESTS`, the per-query runners `build/tests/inc/<workload>/<query>/{verify,bench}_<query>`.

Python binding (needed by the Python runners and tests):

```bash
cd tools/python_bind
python3 -m pip install -r requirements.txt
make dev
```

Index selection needs `python3 -m pip install -r selection/requirements.txt`; run
`python3 -m selection --help` from this directory for its commands.

## Tests

```bash
ctest --test-dir build -LE "benchmark|upstream" --output-on-failure  # C++ unit tests
cmake --build build --target check_incremental_audit  # maintenance and recovery on small graphs
cmake --build build --target check_exp1_catalog       # index definitions vs. runners
cmake --build build --target check_rewrite_correctness  # needs the SF1 databases below
cd tools/python_bind && python3 -m pytest tests/ -x
python3 -B -m selection test
```

Each test runs with its fixtures read from the source tree and scratch files under
`build/test-tmp`. The `benchmark` label marks timing programs and `upstream` the plan tests
inherited from NeuG (`tests/compiler`), whose expected plans predate this planner's plan
encoding; the command above leaves both out. The JSON extension test is built only with
`-DBUILD_EXTENSIONS=json`. `check_rewrite_correctness` runs 90 SF1 cases of the BI, LSQB,
FinBench and Hetionet queries of Exp-1 with automatic rewriting off and on, and compares both with
stored Neo4j results. It copies index-free SF1 databases and builds the Exp-1 NeuG indexes into the
copies: set `PATHFOLD_REWRITE_DB_ROOT` and `PATHFOLD_EXPERIMENT_DOCS` (see below). After a query or
index definition changes, run `tests/rewrite/refresh_config.py` and then
`tests/rewrite/neo4j_references.py` against Neo4j holding the same SF1 data.

`verify_<query> <db> <update_pct>` checks one index on a database: it compares incremental
maintenance after deletes and inserts with a full rebuild, value by value. The runners modify the
database they are given, so always pass a copy.

## Paths and environment variables

No tool assumes a machine-specific location. Paths come from arguments or from:

| Variable | Meaning |
|---|---|
| `PATHFOLD_DATA_DIR` | Loaded NeuG databases (`bi_sf1`, `ic_sf0.1`, `finbench_sf1`, ...) and parameter files. `tests/inc` verify/bench drivers default to `$PATHFOLD_DATA_DIR/<db>` and **modify it in place**: pass a copy. Without the variable they require an explicit database argument. Example programs default to `./data`. |
| `PATHFOLD_EXPERIMENT_DOCS` | Checkout of the experiment package (index definitions, baseline queries, query renderers). |
| `PATHFOLD_REWRITE_DB_ROOT` | Index-free SF1 databases for `check_rewrite_*` (`db`, `db-lsqb`, `db-finbench`, `db-hetionet`); copied before use. |
| `PATHFOLD_WORK_DIR` | Optional. When set, run outputs, scratch copies and temporary files must resolve beneath it. |

Dataset import configs under `tests/resources/*/configs` use `/path/to/datasets/...` placeholders; point `location` at your CSV snapshot.

## License

PathFold is derived from NeuG and is distributed under the Apache License 2.0 (`LICENSE`). See
`NOTICE.txt` and `THIRD_PARTY_LICENSES.md` for third-party components.
