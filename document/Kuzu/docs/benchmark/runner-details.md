# Kuzu runner behavior

Formal performance runs reuse one database and connection. Configure database and connection threads identically, and use the same resources for baseline and optimized runs. The default maximum variable-path depth is 100. Set `--var-length-max-depth` explicitly if needed and use the same value on both sides.

Building helper properties or relationships writes to the database, so optimization uses an independent baseline copy. For each parameter group, prepare materializations, run all warmups and formal measurements, then advance to the next group. Correctness checks preserve row order, duplicates, paths, and integer precision.

Compute performance means from complete formal samples. Database opening, setup, and result writing are outside timing. See [running queries](run-queries.md) for options and [Exp1 Part1](../../../experiments/exp-1/part1/README.md) for the protocol.
