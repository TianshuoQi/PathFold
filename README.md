# PathFold

PathFold accelerates analytical graph queries by folding paths into the graph.
This repository is the artifact of the paper
*Accelerating Graph Queries by Folding Paths into the Graph*.

## Overview

Analytical graph queries spend most of their time in pattern matching, because the matches of a
pattern multiply along its paths. Yet a query often needs only one value per binding of a few
vertices, such as a count. Different queries also share path patterns, and the matches of a path,
grouped by one or both of its endpoints, can be folded into values that a vertex or an edge can hold.

A **path fold index** precomputes such values for a path query and stores them on the vertices and
edges of the graph itself. Queries then read the stored values in place of the path. One definition
covers three kinds of index:

| Type | What it stores | Example |
| --- | --- | --- |
| **A** (aggregate) | an aggregate over the matches of a path, on an endpoint | the number of compounds that bind a gene |
| **S** (shortcut) | an edge that replaces a multi-hop path | each message linked to the root post of its reply thread |
| **P** (pushdown) | a property copied along a path | the country name of each person |

PathFold keeps every index linear in the size of the graph. An index keyed on one vertex has at most
one entry per vertex. An index keyed on a pair of vertices adds a new edge per entry only when the
path has a pivot, an element whose binding determines the match, so that the pivot bounds the new
edges by the vertices or edges of the graph; otherwise it stores its entries on existing edges. An
index thus has at most |V| + |E| entries. Exp-2 measures its
size. A rewritten query is still a graph query, so it runs on an unmodified engine. PathFold uses the linear structure of paths to:

1. **rewrite** queries to read the indexes, provably preserving their answers under bag semantics;
2. **maintain** the indexes after updates, by propagating each change along the paths;
3. **select** indexes for a workload under a space budget.

## Defining an index

An index is declared with `FILL`: a target (a vertex property, an edge property, or a new edge
type) and the path query whose results fill it.

```cypher
// Type P: push the country name down to each person.
ALTER TABLE PERSON ADD IF NOT EXISTS countryName STRING DEFAULT '';
FILL PERSON(countryName) FROM (
  MATCH (country:PLACE)<-[:ISPARTOF]-(:PLACE)<-[:ISLOCATEDIN]-(person:PERSON)
  RETURN person.id, country.name);

// Type A: count, per gene, the compounds that bind it.
ALTER TABLE Gene ADD IF NOT EXISTS het_binds_cbg_from_compound_count INT64 DEFAULT 0;
FILL Gene(het_binds_cbg_from_compound_count) FROM (
  MATCH (c:Compound)-[:BINDS_CbG]-(g:Gene)
  RETURN g.id, count(*) AS het_binds_cbg_from_compound_count);

// Type S: a shortcut edge from every message to the root post of its thread.
CREATE REL TABLE IF NOT EXISTS ROOT_POST(from COMMENT to POST, from POST to POST);
FILL ROOT_POST() FROM (
  MATCH (post:POST)<-[:REPLYOF*0..]-(message:COMMENT:POST)
  RETURN DISTINCT message.id, post.id);
```

Queries are written against the original schema, and their text is never changed to name an index.
The rewriter decides where an index applies and replaces the path with a read of the stored values.
In the experiments the indexes of each query are selected by hand; when the indexes of a whole
workload share one database, the runner passes that selection outside the query text (see
[Exp-1 Part 1](document/experiments/exp-1/part1/README.md#index-selection-per-query)).

## Components

- **PathFold on NeuG** ([`PathFold/`](PathFold/README.md)). The full system is implemented in
  [NeuG](https://github.com/alibaba/neug), an open-source embeddable graph database. It contains:
  - the `FILL` statement and the index catalog;
  - the query rewriter, which runs after binding;
  - incremental maintenance on every edge insertion and deletion;
  - index selection under a space budget.

  The baseline is the same build with PathFold disabled.
- **Standalone rewriter** ([`CICO/`](CICO/README.md)). It takes the index declarations and a query
  in the Cypher dialect of Neo4j or Kùzu, and returns the rewritten query in the same dialect. With
  it, the indexes are stored in an unmodified Neo4j or Kùzu graph as ordinary properties and edges,
  and the rewritten queries run there. The paper calls these setups Neo4j+ and Kùzu+.

## Repository layout

| Directory | Contents |
| --- | --- |
| [`PathFold/`](PathFold/README.md) | The PathFold engine (NeuG with path fold indexes): source code and build instructions, the index definitions of the covered queries, correctness and maintenance tests, and the index selection pipeline |
| [`CICO/`](CICO/README.md) | The standalone rewriter, with its bundled Cypher compiler and the Neo4j, Kùzu and NeuG dialects |
| [`document/`](document/README.md) | The experiment package: dataset import tools, the original and rewritten queries and index definitions for every system, parameters, engine configurations, and the protocol and scripts of each experiment |

Measured results are not part of the repository: each experiment writes its samples, logs and
summaries outside the checkout.

## Getting started

1. Build the engine as described in [`PathFold/README.md`](PathFold/README.md#build), and the
   standalone rewriter as described in [`CICO/README.md`](CICO/README.md#build).
2. Download and import the datasets with the
   [dataset acquisition guide](document/experiments/datasets.md).
3. Run an experiment by following its protocol in
   [`document/experiments/`](document/experiments/README.md), from the `document/` directory.

## Benchmarks

| Dataset | Vertices | Edges | Covered queries | Indexes | Types |
| --- | ---: | ---: | ---: | ---: | --- |
| LDBC SNB BI | 27.2 M | 170.3 M | 17 / 20 | 31 | P, A, S |
| LDBC FinBench | 5.4 M | 26.6 M | 6 / 13 | 10 | A |
| LSQB | 35.5 M | 217.0 M | 7 / 9 | 13 | P, A |
| Hetionet v1.0 | 47.0 K | 2.3 M | 26 / 26 | 23 | A |
| TPC-H | 86.6 M | 272.5 M | 15 / 22 | 18 | P, A |
| **All** | | | **71 / 90** | **95** | |

Graph sizes are at SF10 for LDBC SNB BI, FinBench, LSQB and TPC-H. TPC-H is modeled with one vertex
type per table and one many-to-one edge type per foreign key, and its queries are translated from SQL
to Cypher. Parameterized queries (BI, FinBench, TPC-H) run with ten random parameters each.
Type A includes aggregates keyed by a pair of vertices and stored on a new edge between them:
`FINBENCH_TCR10_INTERSECTION` and `FINBENCH_TCR13_TRANSFER_AGG` on FinBench, and `q5_index` on LSQB.

## Experiments

| Experiment | What it measures |
| --- | --- |
| Exp-1 ([part 1](document/experiments/exp-1/part1/README.md), [part 2](document/experiments/exp-1/part2/README.md)) | Query speedup on NeuG, Neo4j and Kùzu (1 and 32 threads), and against the G-View graph view system |
| [Exp-2](document/experiments/exp-2/README.md) | Index construction time and index size |
| [Exp-3](document/experiments/exp-3/README.md) | Query rewriting time |
| [Exp-4](document/experiments/exp-4/README.md) | Index maintenance time under edge updates, compared with rebuilding |
| [Exp-5](document/experiments/exp-5/README.md) | Index selection under a space budget (Greedy vs. OPT vs. frequency-based) |
| [Exp-6](document/experiments/exp-6/README.md) | Scalability with the scale factor |

Systems compared:
- NeuG, run in embedded mode;
- Neo4j Community 5.26.28, with GDS 2.13.2 for the weighted shortest paths of BI15, BI19 and BI20;
- Kùzu 0.10.0;
- G-View.

Environment:
- a Linux server with 64 Intel Xeon Skylake vCPUs and 256 GiB of memory;
- one query at a time, on a single execution thread unless stated otherwise;
- each experiment runs 3 times after 1 warm-up run, and the mean is reported.

## Citation

```bibtex
@misc{pathfold,
  author = {Tianshuo Qi and Qiang Yin and Feiyang Zheng and Wenkai Ding and Sixuan Sun},
  title  = {Accelerating Graph Queries by Folding Paths into the Graph},
  year   = {2026}
}
```

## License

Apache License 2.0; see [LICENSE](LICENSE). This covers the whole repository, including `CICO/` and
`document/`. Code derived from NeuG and from Kùzu keeps its upstream notices
(`PathFold/LICENSE`, `PathFold/NOTICE.txt`, `PathFold/THIRD_PARTY_LICENSES.md`); vendored libraries
under `third_party/` keep their own licenses.
