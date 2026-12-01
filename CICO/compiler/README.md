# Cypher compiler

The rewrite engine (`engine/rewrite_engine.cc`) uses this Cypher compiler, including the parser, binder, index rewriters (with RewriterV4 as the main entry point under `src/compiler/binder/rewriter/`), planner, and gopt. The code originated in NeuG (PathFold). It is now maintained as part of CICO, so edit the source here.

## Repository layout

| Path | Contents |
| --- | --- |
| `include/neug/…`, `src/…` | Compiler source. The C++ namespace and header prefix remain `neug` to simplify comparison with upstream. |
| `proto/` | Plan and response protobuf definitions. The build generates code using a protoc binary built from source. |
| `grammar/` | The `Cypher.g4` grammar and keyword list. The parser in `third_party/antlr4_cypher` is generated from the grammar. |
| `generated/` | Build-time constant headers such as `config.h` and `system_config.h`, and an empty extension loader |
| `stubs/execution_stubs.cc` | Three execution-layer symbols referenced by the compiler, described below |
| `upstream/` | Upstream sync metadata, including `sources.txt` (430 compiled translation units), `patches/` (applied CICO changes to upstream), and `provenance.json` (source commit and file hashes) |
| `CMakeLists.txt` | The `cypher_compiler` target, an object library linked in full into `cico_engine` |

Common entry points include the following.

- `src/compiler/main/client_context.cpp` contains `ClientContext::prepare`, which the engine calls for binding, rewriting, and planning.
- `src/compiler/binder/rewriter/rewriter_v4.cpp` contains the main index rewriting flow.
- `src/compiler/binder/bind/copy/bind_fill.cpp` binds `FILL` index definitions.
- `src/compiler/catalog/` and `src/compiler/main/metadata_manager.cpp` handle the in-memory catalog and schema loading.

## Scope

The distribution includes the compiler and its direct dependencies, such as utilities, generated protobuf code, value and column types, and CSV readers and writers. The NeuG execution engine, storage engine, and transaction layer are outside this scope. To determine what to include, all 544 NeuG object files were linked statically into the engine. The link map showed how each non-compiler object was pulled in. The compiler references execution-layer code in only three places, all reached only during plan **execution**. Consequently, `upstream/sources.txt` lists all 376 compiler objects and the 54 supporting objects still needed after replacing those three references. The headers are the dependency closure listed by their `*.o.d` files.

`stubs/execution_stubs.cc` defines the three symbols. `match_files_with_pattern` is the glob helper copied verbatim. `FillIndexMaintenanceRegistry::Unregister` is called by `DROP INDEX` only when a storage engine is present. `parallel_weighted_shortest_path_procedure` is the execution body of a `CALL` procedure. The latter two throw `NOT_SUPPORTED` if called. These paths are unreachable because `cico_engine` never opens a database.

## Development and upstream synchronization

- Edit the source here for routine development.
- To merge new upstream NeuG changes, put local changes into patches under `upstream/patches/`, add them to `series`, and run
  `python3 tools/sync_compiler.py --neug-source /path/to/PathFold --clean` with a built NeuG checkout. The tool recopies the source and header dependency closure, applies patches in order, fails on a context mismatch, and updates `provenance.json`. Add any new upstream compiler source files to `sources.txt` first.
- The bundled compiler is based on PathFold commit `c988ea9d`. `upstream/patches/series` gives the order of the CICO patches. `upstream/provenance.json` records the upstream source hashes and Git blob hashes of the bundled files touched by the patch series.

The compiler is licensed under Apache-2.0 (`LICENSE`). Parts of the compiler originated in Kùzu (MIT).
