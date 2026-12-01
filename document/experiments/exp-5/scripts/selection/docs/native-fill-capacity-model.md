# Native FILL storage capacity

The `native_transactional_fill_capacity_v4` model prices the persistent files
of a freshly filled native view and the subsequent checkpoint/reopen. Its row
input comes from source statistics and structural row bounds. Candidate FILL
output counts, allocated bytes, execution times, and manual candidate names are
not estimator inputs.

The row and slot inequalities below are bounds. The final byte price remains
an estimate: existing source capacities use the normalized snapshot prior,
STRING payloads retain the declared average-length assumption, and catalog and
filesystem metadata use explicit reserves. Transient execution memory, undo
logs, WAL, and later graph updates are outside this checkpoint storage budget.

## Actual write routes

`StorageAPUpdateInterface::BatchAddEdges` delegates to an embedded transaction.
The record-batch form reaches `UpdateTransaction::BatchAddEdges`, then invokes
`AddEdge` for each source row. The internal-ID property-free form also delegates
to a transactional batch and inserts each edge through the same CSR growth
operation. Its old precomputed degree/chunk arguments do not reserve exact
adjacency sizes in the AP route.

| Storage being created or changed | Column allocation | Adjacency allocation |
| --- | --- | --- |
| Fresh derived relation, no properties | No column files | Transactional CSR, 8-byte neighbor record |
| Fresh derived relation, one primitive property | Value inline in each CSR; no column files | Transactional CSR; neighbor record includes the value |
| Fresh derived relation, multiple properties or STRING | Transactional column capacity, then reopen minimum | Transactional CSR with 16-byte neighbor/row-ID record |
| Existing relation already using column files | Only newly added columns, using the existing carrier capacity prior | Existing CSR retained |
| Existing relation changes from inline properties to column files | New properties and the prior inline value receive column files | Existing rows are bulk-exported and rebuilt with the separate bulk CSR rule |
| Existing property-free relation gains one primitive property | New value remains inline | Existing rows are rebuilt into the wider inline CSR |

The binder's private aggregate columns are added by `BatchInsertEdgeOpr` before
the first row of a fresh derived FILL is inserted. A conversion of that empty
table does not turn the subsequent insertion into a bulk-reserved write. When
properties are added to a populated source relation, `EdgeTable::AddProperties`
and `dropAndCreateNewUnbundledCSR` do rebuild the existing rows in bulk.

The relevant implementation is in:

- `src/storages/graph/graph_interface.cc`: AP-to-transaction delegation.
- `src/transaction/update_transaction.cc`: per-row edge insertion and column growth.
- `include/neug/storages/csr/mutable_csr.h`: `put_edge` allocation.
- `src/storages/csr/mutable_csr.cc`: bulk rebuild, dump, and single-CSR storage.
- `src/storages/graph/edge_table.cc`: property storage conversion and statistics files.
- `src/storages/graph/property_graph.cc`: capacity minima on reopen.
- `src/execution/execute/ops/batch/batch_insert_edge.cc`: private properties are installed before insertion.
- `src/storages/graph/schema.cc`: inline layout and typed multiplicity rules.

## Transactional capacity bounds

Let `d` be a vertex's final degree in a fresh relation. The first insertion
allocates eight slots. Each later growth changes a full capacity `c` to
`c + floor(c/2)`. Thus `C(0) = 0`, and for `d > 0`:

```
C(d) <= (3*d + 13) / 2
```

For `d <= 8`, the capacity is eight and the inequality holds, with equality at
one. At a later allocation the old full capacity is at most `d - 1`, so the new
capacity is at most `floor(3*(d - 1)/2)`, which is smaller than the stated bound.
If a direction has `R` rows and `V` vertices, at most `min(R,V)` lists are
nonempty. Summing gives the integer bound used independently in both directions:

```
slots(R,V) <= floor((3*R + 13*min(R,V)) / 2)
```

This covers arbitrary skew, sparse vertices, parallel edges, and the worst
allocation threshold. In particular, `R = V` can require eight slots per edge
when every degree is one. An exact `R`-slot or bulk `1.2*R` assumption is invalid
for this route. The formula is monotone, so substituting a source upper bound
for `R` remains safe.

For an unbundled fresh relation, the column table starts at 4096 slots. A full
table grows by `c += floor(c/4)`. Let `T(R)` be the first capacity in that sequence
which is at least `R`. On reopen, `PropertyGraph::Open` retains the existing
capacity and requests at least `max(4096, ceil(6*R/5))`. The model therefore uses:

```
column_capacity(R) = max(T(R), 4096, ceil(6*R/5))
```

Both terms are monotone. This includes the jump from 5120 to 6400 when row 5121
is inserted, as well as the reopen minimum when a sequence capacity is nearly
full. It is computed with integer arithmetic and does not fit a multiplier to
observed files.

## Existing carrier conversion

A bulk rebuild uses `ceil(float(degree) * 1.2f)` for a multiple-edge CSR.
`adjacency_capacity_bound` includes binary32 representation and arithmetic
rounding, plus the ceiling overhead for every possible nonempty vertex. It is
kept as a separate helper; it is not the default for fresh AP FILL.

For each rebuilt direction, the old neighbor file contains at least `R` live
records. Subtracting that minimum from the new upper allocation bounds positive
per-file growth conservatively. Degree-array growth is charged relative to its
minimum old length, and a capacity file is charged in full because the old one
may be absent. A single-edge CSR instead has one neighbor record per reserved
vertex, including vertices with no edge. The model uses the declared typed
multiplicity to distinguish these cases; missing multiplicity evidence charges
the larger alternative.

If conversion creates column storage, the former inline property is charged as
a new column as well as all requested public/private columns. An unbundled
relation's capacity/size statistics file is charged explicitly as 4 KiB. A
single primitive value that remains inline is not also charged as a separate
column file. Neighbor sizes include struct alignment: an empty record is eight
bytes, a record with a one-to-four-byte primitive is twelve, and a record with
an eight-byte value or a row ID is sixteen.

The schema supplied to the estimator must describe the common database before
candidate deployment. The LDBC preparation layer first adds the original SET
target columns, so `source/prepare/schema.yaml` is the appropriate input. The
raw baseline `source-schema.yaml` would falsely charge some conversions again.
The complete hypothetical candidate catalog must also not be used to claim
that a fresh derived relation already exists. The budget and independent native
price entry points forward the preparation schema, while derived relations
always use the fresh route. Missing source layout evidence is labeled explicitly
and charged with a conservative conversion estimate.

## Validation and versioning

`selection/tests/test_native_storage_capacity.py` exercises sparse first-touch
lists, exhaustive small degree skews, parallel edges, allocation boundaries,
large integer arithmetic, inline values, private-state conversion, STRING
layout, sparse single-edge CSRs, absent metadata, and preparation-schema
propagation. Existing physical-price and budget regressions cover the shared
entry points. No database or native engine is run by these tests.

The admission policy is
`metadata_storage_budget_admission_v6_transactional_fill_capacity`. Older
published prices remain historical evidence. A new formal experiment must
regenerate source estimates and all plan prices under its new pinned inputs;
it must not relabel older estimates as results from this model.
