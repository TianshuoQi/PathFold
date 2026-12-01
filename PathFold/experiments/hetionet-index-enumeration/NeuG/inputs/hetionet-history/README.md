# Hetionet candidate index enumeration input

Pass [history.json](history.json) to the enumerator directly. The file carries the query texts and execution counts and can be parsed independently of the query directory. To read each query and its path shape, open [queries.md](queries.md).

| Content | Count |
|---|---:|
| Merged queries | 26 |
| Two-hop queries | 5 |
| Three-hop queries | 18 |
| Four-hop queries | 3 |
| Executions per query | 3 |
| Total executions | 78 |
| Excluded warm-up records | 26 |

The raw input is the 104 records of the benchmark log, which is not part of this artifact; [provenance.json](provenance.json) records its SHA-256, and each record of history.json keeps its source row numbers. This directory drops the warm-up records, merges the 3 executions of each query into one `count=3` history record, and sorts by query ID. The query texts come from the snapshot saved by the earlier enumeration; characters, undirected relationships and MATCH clause boundaries are unchanged.

## Files

| File | Purpose |
|---|---|
| [history.json](history.json) | The only input to pass to the enumerator; contains the dataset identifier, provenance notes and 26 history records. |
| [queries.md](queries.md) | Query IDs, hops, frequencies, path shapes and full Cypher. |
| [provenance.json](provenance.json) | Input statistics, raw sources, content checksums and merge rules. |
| [validation.json](validation.json) | Comparison with the enumeration output before cleanup. |

## One record

The main fields of `2-01-CbGaD`, without checksums and raw record row numbers:

```json
{
  "execution_id": "2-01-CbGaD-history-group",
  "query_id": "2-01-CbGaD",
  "cypher": "MATCH (c:Compound)-[:BINDS_CbG]-(g:Gene)\nMATCH (g)-[:ASSOCIATES_DaG]-(d:Disease)\nRETURN count(*) AS count\n",
  "parameters": {},
  "count": 3,
  "phase": "performance"
}
```

`count=3` means the query ran 3 times in the history. `count(*)` in the Cypher means the query computes the number of path matches; the two are different. These queries have no parameters.

The `source_record_rows` of each record point to the data record numbers of the raw CSV, starting at 1 and excluding the header. `query_sha256` pins the supplied text snapshot. The old logs did not record the text version, so these hashes cannot prove that the snapshot equals the text at historical execution time; the execution counts only represent benchmark frequency.

## Run

Run from `PathFold/experiments/hetionet-index-enumeration`:

```bash
python3 -B NeuG/scripts/index/enumerate_hetionet_history.py \
  --history NeuG/inputs/hetionet-history/history.json \
  --output /tmp/hetionet-candidates.json
```

The run also writes the full statistics `hetionet-candidates.summary.md`, per-candidate and per-query CSV files, and `hetionet-candidates.md`, `hetionet-candidates.html` and `hetionet-candidates.readable.json`; read the overall distribution first, then the explanations, or filter path diagrams by query.

The enumerator reads the `history` array; additional fields such as provenance notes are for manual audit. The enumeration was rerun on the cleaned history: the 258 candidates and 1923 usage plans are identical to those before cleanup, and the candidate link frequencies and coverage status also match; see [validation.json](validation.json).
