# Native G-View

The native runner evaluates Cypher over a raw Neo4j store and binds materialized view records inside the JVM. [Query files](queries/optimized/) and [view catalogs](queries/index/) are organized by workload. See the [query guide](docs/queries.md) for how views correspond to Neo4j indexes.

## Build

Use Neo4j Community 5.26.28, JDK 21, the complete ANTLR 4.13.2 jar and the upstream Git checkout specified in the [source manifest](scripts/build/source.json). The build script extracts the pinned revision, applies the runtime patches, compiles the Java sources and parses the static record definitions. Choose a new external build directory.

```bash
SOURCE=/path/to/GDB_Views_VLDB2025 ANTLR=/path/to/antlr-4.13.2-complete.jar \
JDK=/path/to/jdk-21 NEO4J_HOME=/path/to/neo4j-5.26.28 OUT=/path/to/new-build \
bash G-View/scripts/build/build_native_all.sh
```

With an existing Part2 runtime containing patched `src/` and compiled `classes/`, supply `BASE=/path/to/runtime` in place of `SOURCE` and `ANTLR`.

## Run

Install the Neo4j Python driver. Provide a raw store copy with a `data/` directory, APOC Core from the distribution and a plugin directory containing GDS 2.13.2 for BI. Plan mode checks query files, views and parameter bindings without starting a server.

```bash
python3 G-View/scripts/benchmark/run_gview_all.py --workload bi --plan
python3 G-View/scripts/benchmark/run_gview_all.py --workload bi \
  --database /path/to/raw-store-copy --build /path/to/new-build \
  --neo4j-home /path/to/neo4j-5.26.28 --java-home /path/to/jdk-21 \
  --plugin-dir /path/to/plugins --output /path/to/new-run --check-baseline
```

The default uses all groups, one warmup and three timed executions per group. For a smoke test add `--groups default --reps 1`. Set `--heap`, `--pagecache`, `--tx-memory`, `--port` and `--workers` to fit the host. Timing includes the Bolt request and full result consumption. Static view construction and per-group refresh occur outside query timing. Each run saves its settings, setup events, samples and comparison status in its output directory.
