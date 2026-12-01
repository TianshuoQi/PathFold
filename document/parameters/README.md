# Fixed query parameters

| Workload | Scales | Input |
| --- | --- | --- |
| LDBC BI | SF1, SF3, SF10, SF30 | `bi-sf*/experiment-benchmark.csv`. Exp1 Part1 uses the 17-query [SF10 subset](bi-sf10/exp1-part1.csv). |
| FinBench | SF1, SF10 | `finbench-sf*/experiment-benchmark.csv` |
| TPC-H | SF1, SF3, SF10, SF30 | `tpch-sf*/experiment-benchmark.csv` |

The pipe-delimited columns are `query`, `sample_index` and `parameters` (JSON). Preserve the sample order and engine-specific conversions for typed values. LSQB and Hetionet use an empty parameter group.

SF10 TPC-H contains ten groups per query from Q1 through Q22. The other scales use the same ten groups with Q11’s fraction set to 0.0001 divided by the scale factor. Run `python3 experiments/exp-6/scripts/prepare_exp6_tpch_parameters.py --check` from the repository root to verify the derived files. See [qgen provenance](tpch-sf10/qgen-provenance.json).
