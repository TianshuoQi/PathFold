# Dialect profiles for database integration

Specify the target database dialect when starting the middleware.

```python
IndexMiddleware(schema, dialect='kuzu', constraints='constraints/ldbc-snb.yaml')
```

```sh
python3 -m cico serve --schema S.yaml --dialect kuzu --constraints constraints/ldbc-snb.yaml ...
```

The `dialect` argument selects a **dialect profile** defined in `cico/profiles.py`. The older `--profile` flag still works. The middleware reads ordinary queries in the selected dialect and emits rewrites in that dialect. **FILL queries always use NeuG semantics**, regardless of `dialect`. Send FILL and `DROP_INDEX` to the middleware like other statements. With `--registry`, they update the middleware's index registry. See [Dialects, FILL, and the index registry](../README.md#dialects-fill-and-the-index-registry).

Built-in profiles

| Dialect | Input and output | Relationship uniqueness | Variable-length paths | Type-class notation | Automatically enabled rules |
| --- | --- | --- | --- | --- | --- |
| `neug` | NeuG Cypher (internal dialect) | Homomorphism | Walk | Property | `scalar_regions`, `edge_carriers`, `constraint_retry` (requires loaded constraints) |
| `kuzu` | Kuzu Cypher | Homomorphism | Walk, with a cap of 30 for `*l..` | Property (`PLACE.type='City'`) | `scalar_regions`, `edge_carriers`, `constraint_retry` (requires loaded constraints) |
| `neo4j` | Neo4j Cypher + schema mapping | Isomorphism (distinct relationships within a clause) | Trail | Label (`:City`) | The three rules above plus `path_carriers` and `distinct_partitions` |

The middleware derives the last column from each rule's prerequisites, as described in Section 4. `IndexMiddleware(...).profile.rule_status()` explains why each rule is enabled or disabled.

## Profile components

```python
from cico.profiles import Profile, Semantics, register

register('mydb', lambda constraints=None: Profile(
    name='mydb',
    frontend=MyFrontend(),          # Target Cypher -> internal NeuG Cypher (input translation)
    dialect=MyDialect(),            # Bound IR -> target Cypher (output printing)
    semantics=Semantics(...),       # Differences in matching semantics between the target and NeuG
    disabled=frozenset(),           # Optionally disable rules for troubleshooting
    description='...',
    constraints=load_constraints(constraints) if constraints else None))
```

You can then use `IndexMiddleware(..., dialect='mydb')` or `--dialect mydb`. The core flow reads `semantics` and checks the hooks the frontend and dialect implement. It makes no decisions based on the dialect name. As described in Section 4, the middleware derives which rules to enable.

### 1. Frontend (input translation)

Translate read-only target queries into internal Cypher that NeuG can bind. Raise `cico.errors.Unsupported` if translation fails. The middleware passes that QueryPart through verbatim. The frontend has the following requirements.

- **Bindable output.** The translated text must bind in NeuG. Reject syntax NeuG cannot support at translation time. `cico/surface.py` performs an additional check.
- **Explicit semantic differences.** Translate constructs whose semantics differ from NeuG into equivalent internal syntax or mark them as unsupported. For example, translate Neo4j's relationship uniqueness into `id(r1) <> id(r2)`.
- **Required methods.** Implement `to_internal(cypher)`, `parameter_types(types)`, `ddl_to_internal(statement)`, and `table_to_internal(name)`. A system with the same syntax as NeuG can inherit `cico.frontends.KuzuFrontend`. For larger syntax differences, see `Neo4jFrontend` in `cico/neo4j.py` and its mapping files.
- FILL uses NeuG directly and bypasses the frontend, so CICO no longer calls `fill_to_internal`.

### 2. Dialect (output printing)

Inherit `cico.dialects.Dialect` and override only the forms that differ from NeuG, including identifiers, labels and label unions, relationship types, variable-length paths, literals, function names, CAST, materialization DDL (`add_column_ddl`, `create_rel_table_ddl`), and writeback (`fill_statement`). The verification guard translates output back through the frontend into the internal dialect, binds it again, and compares its structure. If printing fails verification, CICO returns the original text.

### 3. Semantics

| Field | Values | Purpose |
| --- | --- | --- |
| `relationship_uniqueness` | `homomorphism` / `isomorphism` | Whether two relationship variables in a single MATCH clause can bind to the same edge. For `isomorphism`, the frontend must add or prove their inequality. |
| `variable_length` | `walk` / `trail` | Semantics of variable-length relationships. Trail and walk agree only on relationship types declared `acyclic`. |
| `variable_length_cap` | Integer or None | The target's limit for the open upper bound `*l..` (30 for Kuzu) |
| `type_classes` | `property` / `label` | How the target expresses a type class (City ⊂ PLACE) |
| `procedures` | bool | Whether the target has opaque CALL procedures with type contracts, such as Neo4j APOC |
| `native_ddl` | Regex or None | Native target statements, such as Neo4j `CREATE INDEX`, that CICO passes through verbatim with `route='target'` |

### 4. Shared rules and automatic activation

All dialects share one implementation of the rewrite rules, whose correctness is proved under NeuG (internal dialect) semantics. Hooks handle dialect-specific details such as printing and type-class notation. Each rule declares its requirements in `RULES` in `cico/profiles.py`.

- Hooks, defined as methods or attributes on the frontend or dialect.
- Semantic prerequisites, expressed as requirements on `Semantics`.
- Any required dataset constraints.

CICO enables a rule automatically when the profile satisfies all its prerequisites. Use `get_profile(name, disabled={...})` or the profile's `disabled` field to disable a rule explicitly.

| Rule | Purpose | Prerequisites | NeuG/Kuzu hooks | Neo4j hooks |
| --- | --- | --- | --- | --- |
| `scalar_regions` | Local rewrites of correlated `size()` / `COUNT{}` / `EXISTS{}` (BI8) | None. Probes use the regular frontend, printer, and verification guard. | – | – |
| `edge_carriers` | Rewrites an OPTIONAL existence test to read a relationship-count carrier (BI14) | `dialect.edge_carrier_test`, `frontend.rel_tables` | Two directed OPTIONAL MATCH clauses determine edge direction | An undirected match with `startNode(k) = a` |
| `constraint_retry` | Retries using declared constraints for type-class inference, key identity, and constant keys (BI10/11 and others) | `frontend.relax`, `frontend.key_constants`, and loaded constraints | `cico/relax.py` removes `x.type = 'City'` if implied by a constraint, since type classes are table predicates | `neo4j.py` replaces `:City` with `:Place` because type classes are labels |
| `path_carriers` | Replaces a variable-length path with a relationship carrier | `relationship_uniqueness == 'isomorphism'` and frontend clause analysis | Regular QueryPart rewriting covers this under homomorphism semantics | Clause analysis |
| `distinct_partitions` | DISTINCT counts within `CALL { }` branches | `frontend.rels`, `rel_pairs`, `constraints` | Unimplemented. Kuzu has no `CALL { }` subqueries. | Neo4j frontend |

In Kuzu 0.10, tests confirmed that `start_node(k)` and `k._src` return the start of the traversal for an undirected pattern `(a)-[k]-(b)`. To test the stored edge direction, Kuzu's `edge_carrier_test` uses two directed OPTIONAL MATCH clauses in place of `start_node()`. Multiple edges between the same pair of nodes produce multiple rows with the same existence value. The rule's later `WITH DISTINCT` collapses them.

QueryPart rewriting, parameter specialization, the verification guard, materialization, and the index registry are available for every dialect independently of these rules.

Additional printer hooks include `shortest_length` (`* SHORTEST l..u`, used by Kuzu bi10) and `path_length` (`length(path)`). NeuG cannot parse parameters in path bounds such as `1..$max`. `surface.py` flags these bounds as requiring literals, which triggers parameter specialization. The output applies only to the given parameter values, which `Result.specialized` lists.

## Dataset constraints shared by all dialects

Declare constraints once per **dataset**, using internal table names, in `constraints/<dataset>.yaml`. All dialects share these declarations. See `constraints/ldbc-snb.yaml` for an example.

```yaml
classes:                       # Node classes in the data model
  Message: {tables: [COMMENT, POST]}
  City: {table: PLACE, property: type, value: City}     # Type class expressed as a table predicate
acyclic: [REPLYOF]             # Acyclic relationship types
constraints:
  - {kind: at_most_one, rel: REPLYOF, from: Message}
  - {kind: endpoint_labels, rel: ISLOCATEDIN, from: Person, to: City}
```

Supported kinds are `at_most_one`, `at_least_one`, `endpoint_labels`, `unique_property`, and `required_property` (see `cico/constraints.py`). Constraints are premises for individual rewrite steps. `Result.premises` lists the constraints a rewrite uses. Before relying on these rewrites, run the checks generated by `IndexMiddleware.constraint_checks()` against the target database and confirm zero violations for each check. The generator uses the selected dialect. It emits NeuG/Kuzu Cypher for constraints in the internal vocabulary and Cypher with labels for Neo4j.

Dialects with different vocabulary translate constraints at load time. The Neo4j mapping sets `constraints_file: ../constraints/ldbc-snb.yaml`. `load_mapping` translates relationship table names into Neo4j relationship types and checks that every class name is a Neo4j label with the same meaning.

## New system integration checklist

1. Implement the frontend and dialect. Inherit syntax that matches NeuG.
2. Fill in `Semantics` and check each field against the target system's documentation.
3. Implement the hooks required by the desired rules, as listed in Section 4. The rules activate automatically. Confirm their status with `profile.rule_status()`.
4. Register the profile with `register()` or add it to `PROFILES` in `cico/profiles.py`.
5. For an executor that handles materialization and EXPLAIN preflight checks, see `KuzuIndexExecutor` and `Neo4jIndexExecutor` in `cico/targets.py`. The registry (`cico/registry.py`) is shared across dialects.
6. Follow `tests/test_dialects.py` and `tests/test_rules.py` for regression tests. On a target instance, verify that materialization statements run and rewrite output passes EXPLAIN. For each enabled rule, compare the original and rewritten result multisets on a small graph, following `tests/kuzu_rules_acceptance.py`.
