`estimate_index_queries INPUT.json OUTPUT.json` estimates explicitly supplied
queries against a temporary compiler catalog. It never executes the queries or
their materializations. The caller supplies the generated rewritten query; the
tool does not search for an implicit index rewrite.

```json
{
  "schema": "catalog/schema.yaml",
  "stats_path": "catalog/statistics.json",
  "catalog_fills": [
    "FILL Person(out_count) FROM (MATCH(p:Person)-[:KNOWS]->(q:Person) RETURN p.id,count(*))"
  ],
  "queries": [
    {
      "id": "generated-plan-1",
      "cypher": "MATCH(p:Person) WHERE p.out_count <> 0 RETURN p.id",
      "execution_plan": true,
      "wire_columns": true
    }
  ]
}
```

The schema must already declare all physical tables and public properties.
Optional `catalog_fills` supplies the source definitions of these physical
objects, in dependency order. Each item must contain exactly one FILL statement;
ordinary COPY, arbitrary statements, and duplicate definitions are rejected.
Binding registers the materialization contract and marks it READY only in the
temporary, nonpersistent compiler catalog. No FILL pipeline is executed, and no
graph database is needed when `schema` and `stats_path` are supplied.

These definitions let existing cardinality estimation use proven relationships
between a materialization and source statistics. For example, an unfiltered
single-edge COUNT property can use the observed number of source vertices with
nonzero degree, and an existing grouped COUNT relationship can prove that its
COUNT(*) value is positive. They do not create observations for arbitrary views,
relax the estimator's contract checks, or supply costs from a rewrite search.

The executable forces `NEUG_DISABLE_INDEX_REWRITE=1` before binding definitions
or preparing queries, regardless of its inherited environment. It also rejects
an execution-preparation result reporting any implicit rewrite alternatives,
comparisons, or failures. Output records `uses_fill_rewriter: false`,
`implicit_rewrite_disabled: true`, `executes_queries: false`,
`executes_fills: false`, and the registered catalog entry names. This keeps the
same source definitions usable in independent estimation and in a separate
production-rewrite validation step without making selection depend on that
validation.

Use `execution_plan: true` for comparable complete-query costs after ordinary
query preparation and optimizer passes. Its `execution_cost` field contains the
execution-work model score; the legacy `cost` field uses planner cost units and
is a different metric. Parameter values must already be bound for execution
preparation. `wire_columns: true` also exports the actual output-name/type
contract. Optional `physical_features: true` builds and exports a physical
pipeline without executing it.

Metadata-only regression coverage is in
[`test_estimate_index_queries.py`](../../tests/unittest/test_estimate_index_queries.py).
Set `INDEX_QUERY_ESTIMATOR` to the desired executable and `LD_LIBRARY_PATH` to its
matching library directory when testing a frozen engine.
