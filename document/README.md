# PathFold experiments

Start with the [six experiment protocols](experiments/README.md). They identify the required databases, fixed inputs, entry points, and measurement boundaries. This directory is the experiment package of the PathFold artifact; the guides call it the repository root. Run commands from `document/` unless a guide specifies another directory. The PathFold engine (NeuG) is built from [`../PathFold`](../PathFold).

| System | Material |
| --- | --- |
| [Neo4j](Neo4j/README.md), [Kuzu](Kuzu/README.md), [NeuG](NeuG/README.md) | Import tools, original queries, index definitions and optimized queries |
| [G-View](G-View/README.md) | Native runtime build, view catalogs and in-process queries |
| [Parameters](parameters/README.md) | Fixed inputs by workload and scale |

Keep datasets, database copies, software builds, samples and logs outside the checkout. Use identical parameters for paired runs, retain full precision in calculations and round displayed results to three decimal places.
