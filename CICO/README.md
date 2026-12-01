# CICO

CICO (Cypher In, Cypher Out) is a middleware for graph databases that lets you define, build, and manage indexes and materialized views. It automatically rewrites incoming Cypher queries to use them when applicable and emits Cypher in the target database’s dialect.

```
Cypher in the target dialect ──► [CICO] ──► Rewritten Cypher in the same dialect ──► Neo4j / Kuzu / NeuG …
       FILL / DDL             ──► [CICO] registers indexes at runtime and maintains the middleware's schema
```

- **Runtime index registration.** Send `FILL T(col) FROM (...)` after startup to register an index. CICO also supports `ALTER TABLE`, `CREATE REL TABLE`, and `DROP TABLE`. If a FILL target column or derived relationship table is missing, the middleware infers its type from the source query, creates it, and returns the inferred DDL.
- **Safety contract.** CICO returns either a rewrite semantically equivalent to the input or the original input verbatim. It translates every rewrite back into the internal dialect, binds it again, and compares its structure with the plan selected by the compiler. It returns a rewrite only if the comparison succeeds and the rewrite reads an index column or derived edge.
- **QueryPart rewriting.** CICO splits the query into QueryParts at top-level `WITH` clauses, rewrites each part independently, and splices the results into the original text. The semantic equivalence theorem for QueryPart index rewriting establishes equivalence for an individual part under any input binding. Use `IndexMiddleware(..., scope='query')` to rewrite the whole statement.
- **Bundled compiler.** The engine uses the [Cypher compiler](compiler/README.md) in `compiler/`, including the binder and index rewriters such as RewriterV4. The compiler originated in NeuG and is maintained and built directly from source in this repository. The engine compiles queries without opening a database.
- **Resource limit.** The engine process has an 8 GB address-space limit by default (`CICO_ENGINE_MEMORY_GB`). If the engine exceeds the limit, CICO returns the original request, restarts the engine, and registers all FILL definitions again.
- **Index materialization.** `build_statements()` and `cico build` translate registered FILL definitions into index construction statements the target system can execute, including DDL, resets, and writeback. The middleware can build indexes on Kuzu and Neo4j.
- **Dialect support.** CICO includes the `neug`, `kuzu`, and `neo4j` dialects. See [the dialect guide](docs/dialects.md) to add a system.

## Build

The build requires Linux, GCC ≥ 11 or Clang with C++20 support, CMake ≥ 3.20, the OpenSSL development package (`libssl-dev`), Python ≥ 3.10, and PyYAML.

```sh
tools/fetch_deps.sh                          # Optionally download and verify pinned third-party source archives in .deps/
cmake -S . -B build -DCMAKE_BUILD_TYPE=Release   # Add -G Ninja for a faster build
cmake --build build -j
pip install pyyaml
```

The build produces `build/bin/cico_engine`. Python finds it automatically, and `CICO_ENGINE` can specify an alternate path.

- **Components.** The build compiles `compiler/` into `cypher_compiler` and links it with `engine/` into `cico_engine`. The repository includes small libraries in `third_party/`, including antlr4, re2, utf8proc, and several header-only libraries. [`cmake/Dependencies.cmake`](cmake/Dependencies.cmake) fetches Abseil 20240116.0, Protobuf 29.6, yaml-cpp 0.8.0, glog 0.6.0, and Arrow 18.0.0 with SHA-256 verification. NeuG uses the same versions. The first build takes a few minutes, mostly for Arrow and Protobuf.
- **Offline build.** Configuration uses the archives downloaded by `tools/fetch_deps.sh` into `.deps/` when available. Change the directory with `-DCICO_DEPS_DIR`. You can also use `-DFETCHCONTENT_SOURCE_DIR_<ABSL|PROTOBUF|YAML_CPP|GLOG>=<source-dir>`, `-DCICO_ARROW_SOURCE_DIR=<arrow-source>`, or `-DCICO_USE_SYSTEM_ARROW=ON`.
- **Build options.** `-DCICO_OPTIMIZE_FOR_HOST=ON` enables `-march=native`, the NeuG default, and produces a host-specific binary.
- **Optional NeuG executor for testing.** `tools/neug_exec` executes Cypher against a NeuG *database* for end-to-end comparisons with NeuG as the target system (`tests/e2e_neug.py`). The executor links an external NeuG build since the NeuG database is an external target, as are Kuzu and Neo4j. Enable it with `-DCICO_BUILD_NEUG_EXEC=ON -DNEUG_SOURCE_DIR=/path/to/PathFold`.
- **Merging upstream NeuG changes.** If you need to sync with upstream, use `tools/sync_compiler.py`. See [the compiler README](compiler/README.md).

## Usage

Run the following commands from the repository root. Set `PYTHONPATH=/path/to/CICO` when importing from another directory.

### Python

```python
from cico import IndexMiddleware
with IndexMiddleware('schemas/ldbc-bi.yaml', dialect='kuzu', constraints='constraints/ldbc-snb.yaml') as mw:
    mw.execute("FILL PERSON(countryName) FROM (MATCH (c:PLACE)<-[:ISPARTOF]-(:PLACE)"
               "<-[:ISLOCATEDIN]-(p:PERSON) RETURN p.id, c.name)")
    r = mw.execute(query_text, parameter_types={'tag': 'STRING'})   # Pass parameters={...} to infer types automatically
    r.cypher, r.rewritten, r.reason, r.indexes
    mw.drop_index('PERSON(countryName)')
```

`Result.reason` can have the following values.

- `rewritten` means the rewrite passed verification. When `specialized` is nonempty, the index applies only to those parameter values. CICO inlines them as literals, and the rewrite is valid only for those values.
- `no_index_selected` means no index matched or the rewritten statement read no index.
- `not_read_only` means CICO leaves the write statement unchanged.
- `unsupported` means the selected plan contains a construct the printer cannot emit.
- `frontend_unsupported` means the source dialect contains a construct the frontend cannot yet translate.
- `verification_mismatch` or `verification_bind_failed` means the rewrite failed verification.
- `engine_error:<stage>` means the compiler reported an error at that stage.

For all values other than `rewritten`, `cypher` is the original input. FILL and DDL results include `index_id`, `entries`, and `inferred_ddl`.

When a selected FILL is independent of a node key's value, CICO keeps a runtime key selector such as `$id` in the output. It also keeps a Neo4j `duration({hours: $delta})` predicate when the selected FILL has no duration condition. A reusable aggregate-threshold rewrite retains its source-row guard, so the output remains correct for thresholds that admit zero-valued groups. Fixed-window FILLs still report their window parameters in `specialized`; callers must rebuild those indexes for a different window.

### Dialects, FILL, and the index registry

At startup, specify the target database dialect with `IndexMiddleware(schema, dialect='kuzu', constraints='constraints/ldbc-snb.yaml')` or the CLI flags `--dialect kuzu --constraints ...`. The dialect profile defines input translation, output printing, and semantic differences. All dialects share the rewrite rules. Each rule declares the hooks and semantic prerequisites it needs, and CICO enables it automatically when those requirements are met. `profile.rule_status()` explains each rule's status. **CICO always binds FILL using NeuG semantics**, regardless of the dialect.

With `--registry R.yaml`, add and remove indexes through the statement interface. The middleware alone writes the registry file.

| Statement | Effect | `Result.reason` |
| --- | --- | --- |
| `FILL T(c) FROM (<NeuG query>)` | Adds a new identity, leaves an equivalent definition intact, or replaces a different definition for the same identity and rebuilds it and its dependents in dependency order | `added` / `unchanged` / `changed` + `:active` or `:pending`; on failure, `failed:<stage>` |
| `DROP_INDEX T(c)` (`DROP_INDEX IF EXISTS ...`) | Removes and deactivates the registry entry if no downstream index reads it. The physical carrier stays in the database. | `removed` / `failed:dependents` / `failed:missing` |
| Other DDL | Passes the target database's own statement through verbatim | `target_ddl` (`route=target`) |

For each change, CICO first compiles the full registry and checks binding, carrier overlap, dependencies, and the materialization plan. It then runs an EXPLAIN preflight on the target database for the statements it plans to build. After the preflight succeeds, CICO writes the registry atomically, builds in dependency order, and activates the indexes once the receipt (`--index-state`) is on disk. To import a NeuG index script with DDL in one step, run `python3 -m cico import ... --registry R.yaml SCRIPT.cypher`. See `indexes/ldbc-bi-kuzu.cypher` for an example.

### Command line

```sh
python3 -m cico rewrite --schema S.yaml --dialect kuzu --index-script index.cypher \
    --query "MATCH ..." --param-types '{"tag":"STRING"}'
python3 -m cico script  --schema S.yaml --dialect neug --file statements.cypher     # Script with DDL, FILL, and queries
python3 -m cico serve   --schema S.yaml --dialect neo4j --index-script index.cypher --port 8765
python3 -m cico build   --schema S.yaml --dialect kuzu --index-script index.cypher       # Index construction statements in the target dialect
python3 -m cico schema  --kuzu /path/to/kuzu-db --reference graph.yaml --output S.yaml  # Extract the target schema
# For Kuzu, import and materialize the index script, then run the service. Requires the kuzu Python package.
python3 -m cico import --schema schemas/ldbc-bi.yaml --dialect kuzu --constraints constraints/ldbc-snb.yaml \
    --registry kuzu-bi.registry.yaml --index-state kuzu-bi.state.json --kuzu-db /path/to/kuzu-bi \
    --materialize-new indexes/ldbc-bi-kuzu.cypher
```

The schema must describe the target system. Property types can differ between systems for the same dataset. Use `cico schema --kuzu` to extract the target schema. For schema-free Neo4j, use the Kuzu schema for the same dataset with the mapping files in `profiles/`. To build indexes, execute all `ddl` statements first, then all `reset` statements, and finally all `fill` statements.

### HTTP interface (`cico serve`)

| Request | Description |
| --- | --- |
| `POST /statement {"cypher", "parameters"?, "parameter_types"?, "index_id"?}` | Executes one FILL statement, DDL statement, or query and returns a Result |
| `POST /script {"script"}` | Splits the script at semicolons and executes the statements in order |
| `POST /index {"id", "fills": [...]}` | Registers a multi-branch index atomically, rolling back all branches on failure |
| `POST /index/neo4j {"script", "id"?, "parameters"?}` | Registers a Neo4j materialized index script |
| `DELETE /index/<id>` | Deletes an index |
| `GET /indexes`, `GET /registry`, `GET /schema`, `GET /health` | Shows registered indexes, the registry, the current schema, or health status |
| `GET /build` | Returns index construction statements for registered indexes in the target dialect |

## Porting to a new system

See the step-by-step [integration guide and runnable example](guide/new-database.md).

The **dialect** prints Bound IR as target syntax, and the **frontend** translates target syntax into the internal NeuG dialect. To add a system, write a schema mapping file if the schema differs, subclass `Dialect` in `cico/dialects/` to override differences, implement a frontend if the input syntax differs (see `cico/neo4j.py`), and call `register()` in `cico/profiles.py`. The verification guard translates output in the new dialect back to the internal dialect and binds it again, returning the original query if an error occurs in the dialect implementation. See [the dialect guide](docs/dialects.md) for supported semantic differences, including Neo4j relationship uniqueness, subtype labels, trail and walk semantics for variable-length paths, and missing functions.

## Repository layout

```
cico/                           Python middleware: middleware.py (IndexMiddleware), printer.py, canonical.py (verification guard),
                                materialize.py, registry.py, targets.py, dialects/, neo4j.py, server.py, __main__.py …
schemas/ constraints/ profiles/ Dataset schemas, declared constraints, and Neo4j mappings
indexes/                        Importable NeuG index scripts
tests/                          Unit tests, corpus regression, coverage, and target-system acceptance tests. Equivalent rewrites of baseline queries come from the experiment documentation's `<System>/queries/input/` (disable with CICO_QUERY_INPUT=0).
engine/rewrite_engine.cc        cico_engine: compile-only rewrite service with an in-memory catalog, runtime FILL, and selected-plan replay over JSON Lines
engine/bound_ir.h               Bound IR v2 serialization from the engine to the Python printer
compiler/                       Cypher compiler source (parser, binder, index rewriters, planner), protobuf definitions, and grammar
third_party/                    Bundled small third-party libraries
CMakeLists.txt, cmake/          C++ build and pinned dependencies
tools/                          fetch_deps.sh (offline dependencies), sync_compiler.py (upstream NeuG sync), neug_exec/ (optional test executor)
guide/                          New database integration guide and example
docs/                           Dialect documentation
```

## Testing

Run these commands from `CICO/` after building the engine. Workload checks read queries, FILL definitions, and parameters from the sibling `document/` directory. Set `CICO_DOCS` to use a separate checkout. Checks use the bundled schemas by default. Set `CICO_SCHEMAS` for schemas extracted from the target database or `CICO_NEUG_DBS` for NeuG stores containing `graph.yaml`.

```sh
python3 -m unittest discover -s tests -v
python3 tests/workload_coverage.py --workloads hetionet ldbc-bi lsqb finbench \
  --output /path/to/work/cico-coverage.json
```

For Kuzu result validation, use a Python environment with the Kuzu package. The validator copies the baseline, builds the indexes on the copy, and compares the original and rewritten results. Use a fresh work directory.

```sh
python3 tests/target_validation.py --system kuzu --workload ldbc-bi \
  --store /path/to/kuzu-bi-baseline --workdir /path/to/work/cico-kuzu \
  --samples 10 --output /path/to/work/cico-kuzu-validation.json
```

For Neo4j, connect the validator to a disposable copy of the baseline database. It materializes the indexes in that database before comparing results.

```sh
python3 tests/target_validation.py --system neo4j --workload ldbc-bi \
  --uri bolt://127.0.0.1:7690 --samples 10 \
  --output /path/to/work/cico-neo4j-validation.json
```

## License

The code in `compiler/` originated in NeuG and is distributed under Apache-2.0 (`compiler/LICENSE`). Each library in `third_party/` retains its own license file.
