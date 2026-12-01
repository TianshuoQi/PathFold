# Selection Python package

The modules in this directory implement candidate admission, cost preparation, rewrite generation, and storage-budget selection. The neighboring `myscripts/` package provides the query-history, native engine, and costing adapters.

Use the [Exp‑5 execution guide](../README.md) for the formal BI SF1 and LSQB SF1 commands. The [native FILL capacity model](docs/native-fill-capacity-model.md) describes the schema and capacity assumptions used in preparing candidate inputs.

The Python module entry point exposes the component commands when the parent `scripts/` directory is on `PYTHONPATH`:

```bash
PYTHONPATH=/path/to/exp-5/scripts python3 -m selection --help
```
