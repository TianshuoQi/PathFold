# Integrating a new database

This guide walks through query rewriting, automatic index construction, and preproduction validation for a new graph database. For systems with syntax close to Kuzu, steps 1–4 typically take half a day to a day.

[`example_mydb.py`](example_mydb.py) is a complete runnable example for a fictional target, `mydb`, that differs from Kuzu in one syntax form. Its tests are in `tests/test_guide_example.py`. See the [dialect reference](../docs/dialects.md) for interface details.

## 0. Understand the integration

```
Target Cypher ──frontend──► Internal Cypher (NeuG dialect) ──cico_engine──► Rewrite plan (Bound IR) ──dialect──► Target Cypher
                                                                                                    │
                    Verification guard: use the frontend to translate output back, bind it again, and compare it to the plan ◄──┘
```

To integrate a database, define a **dialect profile** (`Profile`) with three components.

| Component | Role | Effect of an implementation error |
| --- | --- | --- |
| `frontend` | Translates input from target Cypher to internal Cypher | Returns the original query if translation fails or the verification guard rejects the output |
| `dialect` | Prints the rewrite plan as target Cypher | Returns the original query if the verification guard rejects the output |
| `semantics` | Declares how matching semantics differ between the target and NeuG | **May produce an inequivalent rewrite.** Verify each field against the target documentation. |

All dialects share rewrite rules, QueryPart splitting, parameter specialization, the verification guard, and the index registry. The core flow works independently of dialect names.

The query in an index definition (`FILL`) **always uses NeuG semantics**, regardless of the target dialect. Existing index definitions carry over to the new database.

## 1. Evaluate the target database (about 30 minutes)

Run your queries with an existing dialect to see where the syntax differs.

```python
from cico import IndexMiddleware
with IndexMiddleware('your-schema.yaml', dialect='kuzu') as mw:   # Or use 'neug'
    mw.execute('FILL ...')                    # Your index definition
    r = mw.execute(your_query)
    print(r.reason, r.detail)
```

| Target characteristics | Starting point |
| --- | --- |
| openCypher with syntax close to Kuzu or NeuG | Inherit `KuzuFrontend` and `KuzuDialect` and override the differences, as shown in this guide. |
| Label-based model, dynamic typing, or substantial semantic differences, as in Neo4j | See `Neo4jFrontend` in `cico/neo4j.py` and the schema mapping files (`profiles/*.yaml`). |

The distribution of `Result.reason` values can help locate issues.

- `frontend_unsupported` means some input syntax has no translation. Extend the frontend.
- `verification_*` (such as `verification_frontend_failed` or `verification_mismatch`) means the output syntax is wrong or cannot be translated back. Extend the dialect or frontend.
- `no_index_selected` means there is no applicable index or the compiler cannot handle the query shape, such as a grouping key or filter wrapped in a function. This applies across dialects.

List the **differences** between the target and Kuzu, including function and aggregate names, literals such as dates and durations, CAST, variable-length path syntax, identifier quoting, DDL, writeback syntax, and the semantic differences in step 3.

## 2. Prepare the schema

The middleware needs a YAML schema describing the **actual target types**. Use the format of [`schemas/ldbc-bi.yaml`](../schemas/ldbc-bi.yaml), with `vertex_types`, `edge_types`, and `vertex_type_pair_relations`.

- For Kuzu, run `python3 -m cico schema --kuzu <db> --reference <reference-schema> --output S.yaml`.
- For other databases, write the schema or build an extractor using `cico/introspect.py` as a reference.

Match the target database's types. They can differ between databases for the same dataset. For example, `creationDate` is INT64 in NeuG and TIMESTAMP in Kuzu and Neo4j. An incorrect type can invalidate the rewrite.

## 3. Define the dialect profile

Create `cico/dialects/<yourdb>.py`. You can start by copying [`example_mydb.py`](example_mydb.py). The example target spells the aggregate `sum()` as `total()`.

```python
from cico.constraints import load_constraints
from cico.dialects.neug import KuzuDialect
from cico.frontends import KuzuFrontend
from cico.neo4j import render, tokenize
from cico.profiles import Profile, Semantics

TO_INTERNAL = {'TOTAL': 'sum'}          # Target spelling (uppercase) -> internal spelling

class MyDbFrontend(KuzuFrontend):       # Input translation
    name = 'mydb'
    def to_internal(self, cypher):
        tokens = tokenize(cypher)       # Rewrite tokens so occurrences inside literals stay intact
        for tok, nxt in zip(tokens, tokens[1:]):
            if tok.kind == 'ident' and nxt.text == '(' and tok.upper in TO_INTERNAL:
                tok.text = TO_INTERNAL[tok.upper]
        return super().to_internal(render(tokens))

class MyDbDialect(KuzuDialect):         # Output printing. Override syntax that differs.
    name = 'mydb'
    def aggregate(self, name, args, distinct):
        text = super().aggregate(name, args, distinct)
        return 'total' + text[len('sum'):] if name == 'SUM' else text

def mydb_profile(constraints=None):
    return Profile(
        name='mydb', frontend=MyDbFrontend(), dialect=MyDbDialect(),
        semantics=Semantics(relationship_uniqueness='homomorphism', variable_length='walk',
                            variable_length_cap=None, type_classes='property'),
        description='...',
        constraints=load_constraints(constraints) if constraints else None)
```

### 3.1 Frontend (input)

- `to_internal(cypher)` must produce text NeuG can bind. For constructs with different semantics, translate them into equivalent internal syntax or raise `cico.errors.Unsupported`. CICO passes that QueryPart through verbatim and rewrites the others as usual.
- Override `parameter_types(types)` for parameter type names, `ddl_to_internal(statement)` for target DDL translation, and `table_to_internal(name)` for table name mapping as needed.
- Reuse `cico.neo4j.tokenize/render` for tokens and `cico/normalize.py` for normalization such as converting `coalesce` to CASE.

### 3.2 Dialect (output)

Inherit `KuzuDialect` or `cico.dialects.base.Dialect`. Common hooks include the following.

| Hook | What it controls |
| --- | --- |
| `ident`, `node_pattern`, `rel_types`, `property` | Identifiers, labels, relationship types, and properties |
| `var_length`, `shortest_length`, `path_length` | Variable-length and shortest paths |
| `literal`, `temporal_literal`, `string`, `parameter` | Literals and parameters |
| `aggregate`, `function`, `call`, `SPELLING`, `cast`, `label_of` | Aggregates, function names, and CAST |
| `match_text` | How MATCH clauses are printed. Split clauses for isomorphism-based systems, as in `neo4j.py`. |
| `add_column_ddl`, `create_rel_table_ddl`, `fill_statement` | Materialization statements for carrier columns, derived edge tables, and writeback |

The guard translates output back into the internal dialect via the frontend and binds it again. It returns the original query if the output fails the comparison.

### 3.3 Semantics (check each field against the target documentation)

| Field | Values | Meaning |
| --- | --- | --- |
| `relationship_uniqueness` | `homomorphism` / `isomorphism` | Whether two relationship variables in the same MATCH may bind to the same edge. Kuzu and NeuG allow it (homomorphism). Neo4j requires distinct edges (isomorphism), so the frontend must add `id(r1) <> id(r2)` or prove the variables cannot be equal. |
| `variable_length` | `walk` / `trail` | Whether a variable-length path may traverse the same edge more than once |
| `variable_length_cap` | Integer or `None` | The target's implicit limit for an open upper bound `*l..` (30 for Kuzu) |
| `type_classes` | `property` / `label` | Whether type classes such as City ⊂ PLACE are expressed as property predicates or labels |
| `procedures` | bool | Whether the target has opaque `CALL` procedures with type contracts |
| `native_ddl` | Regex or `None` | Native statements such as `CREATE INDEX` that CICO passes through verbatim to the target database |

**Check the semantics declaration carefully to ensure correctness.** The guard detects frontend and dialect errors, while it relies on the semantics declaration being accurate.

## 4. Register the profile and try it

Add `'mydb': mydb_profile` to `PROFILES` in `cico/profiles.py` so the command line and HTTP service can look it up. For Python-only use, you can call `cico.profiles.register('mydb', mydb_profile)` directly.

```sh
python3 guide/example_mydb.py        # Run the example first
python3 -m cico rewrite --schema S.yaml --dialect mydb --index-script index.cypher --query "MATCH ..."
```

The example prints the rewritten aggregate as `total()`.

```
rewrite: rewritten
MATCH (p:PERSON)-[cico_r1:ISLOCATEDIN]->(c:PLACE) WHERE (p.knowsCount <> 0)
RETURN c.name AS city, total(CASE WHEN (p.knowsCount IS NULL) THEN 0 ELSE p.knowsCount END) AS n
```

Inspect which additional rules are enabled.

```python
mw.profile.rule_status()
# {'scalar_regions': 'enabled', 'edge_carriers': 'enabled',
#  'constraint_retry': 'no declared constraints loaded', ...}
```

Basic QueryPart rewriting requires no additional hooks. CICO enables additional rules when their prerequisites are met.

| Rule | Requirements |
| --- | --- |
| `scalar_regions` | None |
| `edge_carriers` | `dialect.edge_carrier_test` and `frontend.rel_tables`, both inherited from Kuzu |
| `constraint_retry` | `frontend.relax` and `frontend.key_constants`, both inherited from Kuzu, plus loaded dataset constraints from `constraints/<dataset>.yaml` |
| `path_carriers` | `relationship_uniqueness='isomorphism'` and the frontend's clause analysis hooks |
| `distinct_partitions` | `frontend.rels`, `rel_pairs`, `constraints` |

The middleware can now return rewritten Cypher for your application to send to the target database. To build indexes manually, generate statements with `python3 -m cico build ... --dialect mydb`, then run all ddl statements, all reset statements, and all fill statements in that order.

## 5. Enable automatic index construction (optional)

To process `FILL` and `DROP_INDEX` through the registry and materialize indexes automatically, provide an **executor** implementing the interface in `cico/targets.py`.

```python
class MyDbIndexExecutor:
    def __init__(self, client):
        self.client = client
        self.target = 'mydb://host/db#<physical-db-id>'   # Give every physical database, including copies, a distinct ID

    def __call__(self, statement):        # Execute a statement and return after commit
        self.client.run(statement)

    def validate(self, statements):       # Optionally preflight all statements (e.g. EXPLAIN) before the first write
        for s in statements:
            self.client.run('EXPLAIN ' + s)

    def release(self):                    # Optionally release the connection after the build, as embedded databases require
        ...
```

```python
from cico.registry import IndexRegistry
executor = MyDbIndexExecutor(client)
registry = IndexRegistry(mw, 'mydb.registry.yaml', 'mydb.state.json', executor.target, executor=executor)
registry.start()                                   # Compile the registry and build missing indexes
registry.fill('FILL PERSON(knowsCount) FROM (...)')  # Preflight, write the registry, build in dependency order, and activate
registry.drop('PERSON(knowsCount)')
```

The registry is shared across dialects. For databases with a schema, new carrier columns can bind only after the DDL. Follow `KuzuIndexExecutor` in `validate`. Run DDL in a transaction, EXPLAIN the remaining statements, then roll back. The command line (`cico serve/import --registry`) currently supports the Kuzu and Neo4j executors. To add a database, add a matching branch in `cico/__main__.py`.

## 6. Validate before deployment

1. **Unit tests.** Use `tests/test_guide_example.py` and `tests/test_dialects.py` as references. Add cases for successful rewrites and fallbacks when the implementation is wrong.
2. **Constraint checks.** If you use dataset constraints, execute every statement from `mw.constraint_checks()` on the target. Verify zero violations for each. `Result.premises` lists constraints a rewrite uses.
3. **Executable statements.** Run the index construction statements from `build_statements()` on a database copy and run EXPLAIN on the rewrite output.
4. **Result equivalence.** For each enabled rule and typical query, compare the original and rewritten **result multisets** on a small graph or a database copy. See `tests/kuzu_rules_acceptance.py` and `tests/target_validation.py`.
5. **Regression.** Run `python3 -m unittest discover -s tests`.

## 7. Checklist

- [ ] The schema describes the target database's actual types.
- [ ] The frontend produces text NeuG can bind and raises `Unsupported` for syntax it cannot translate.
- [ ] The dialect overrides differing syntax, and materialization DDL and writeback statements run on the target.
- [ ] Relationship uniqueness, variable-length paths, upper bounds, and type classes match the target documentation.
- [ ] The profile is in `PROFILES`, and `rule_status()` matches expectations.
- [ ] The optional executor provides `__call__`, `validate`, and `target`.
- [ ] All constraint checks return zero violations, the result multisets match, and the unit tests pass.

## Troubleshooting

**The query is unchanged and `reason` is `no_index_selected`.** Run the same query with `dialect='neug'`. If that also leaves it unchanged, investigate the index definition or what the compiler supports.

**`verification_frontend_failed`.** The guard could not translate the output back to the internal dialect. Usually the dialect printed syntax that the frontend cannot recognize. For example, the error occurs if the example frontend fails to translate `total` back to `sum`.

**Can I reuse an existing frontend?** Yes. Inherit `KuzuFrontend` without overrides if the target query syntax matches Kuzu exactly.
