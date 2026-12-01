# Runtime environment

| Component | Configuration |
| --- | --- |
| Operating system | Ubuntu 22.04, x86-64 |
| Processor and memory | 64 vCPUs, 256 GB RAM |
| Neo4j | Community 5.26.28, slotted runtime |
| Neo4j JVM | Java 21; Exp1 Part1 uses a 160 GiB heap, 32 GiB page cache, and 160 GiB transaction cap |
| GDS | 2.13.2 for declared graph projections and weighted shortest-path queries |
| Kuzu | 0.10.0; new Exp1 Part1 runs use one thread for the database and connection, with a 128 GiB buffer-pool limit |
| NeuG | Exp1 Part1 uses an explicit Release build; output records hashes of its library, loader, and Python binding |
| Python | 3.10 with the NeuG binding matching its Release library |

Specify query and build threads independently. Earlier Exp1 Kuzu summaries include both one-thread and 16-thread configurations; the result CSV records the actual `query_threads`. The uniform one-thread configuration above applies to new formal Part1 runs. NeuG BI queries use one thread and FILL uses 64 threads. Construction may use a separate resource budget. Run formal timings serially on the machine to avoid competing imports, builds, or queries.

Keep databases, datasets, and run outputs outside the repository. Supply software, source-database, and output paths in the machine configuration. The per-system import and benchmark scripts under `Neo4j/`, `Kuzu/` and `NeuG/` take their default locations from `PATHFOLD_DATA_ROOT` (default: `./data`), which holds `datasets/`, `imported_data/<system>/`, `parameters/`, `sampled_parameters/`, `results/<system>/` and `logs/`; every default can also be overridden on the command line. Scripts that start Neo4j read `NEO4J_HOME` and `JAVA_HOME` when `--neo4j-home` and `--java-home` are not given. See the [Exp1 example](exp-1/machine.example.toml) and [Exp6 example](exp-6/machine.example.toml). Keep connection passwords and machine addresses out of committed files.

Timing starts with query submission and ends after complete result retrieval. Result comparison and log writing occur outside timing. Each experiment and query guide specifies whether DDL, FILL, or graph projection enters the timed interval.
