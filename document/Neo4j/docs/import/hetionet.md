# Import Hetionet into Neo4j

Use the same complete Hetionet v1.0 source graph, preserving node identifiers, types, relationship directions, and parallel edges. Run [import_hetionet.py](../../scripts/import/import_hetionet.py) with an explicit `--source` path and explicit target and software paths. See the script's `--help` for options.

Check counts for each node and relationship type and the graph totals before creating an independent optimized copy. See [data import](sf-datasets.md) for general requirements and [Exp1 Part1](../../../experiments/exp-1/part1/README.md) for the query protocol.
