# Experiment protocols

| Experiment | Measurement | Scope |
| --- | --- | --- |
| [Exp1 Part 1](exp-1/part1/README.md) | Paired query latency | Neo4j, Kuzu and NeuG |
| [Exp1 Part 2](exp-1/part2/README.md) | View comparison | Independent Neo4j baseline, PathFold and native G-View |
| [Exp2](exp-2/README.md) | Index construction | NeuG setup time and index storage |
| [Exp3](exp-3/README.md) | Query rewriting | Native rewrite time and result agreement |
| [Exp4](exp-4/README.md) | Index updates | Incremental maintenance after edge deletion and insertion |
| [Exp5](exp-5/README.md) | Index selection | Storage-budget selection and SF1 query measurements |
| [Exp6](exp-6/README.md) | Scalability | NeuG BI and TPC-H at SF1, SF3, SF10 and SF30 |

Use each protocol’s resource settings, paired inputs and timing boundary. Keep warmups and failed samples out of formal means. Record engine identity and thread counts with the external run outputs.

The [dataset acquisition guide](datasets.md) gives source downloads, layouts, and import entry points for BI, LSQB, FinBench, and Hetionet.
