# Supplementary budget comparisons

The [Exp5 execution guide](../../README.md) describes the standalone BI and LSQB experiment. The utilities here also support external collections of prepared candidate plans, baseline signatures and storage measurements.

`solve.py` and `measure.py` expect a working directory with the external campaign tree under `selection/runs/`. Supply the parent of the packaged `selection` module on `PYTHONPATH`. The measurement driver needs the matching engine and benchmark executable in `NEUG_SMALL_GRID_ENGINE` and `NEUG_SMALL_GRID_RUNNER`.

To exercise index creation, querying and removal on a tiny database, run the following command from the repository root. Use a new sandbox directory and a staged engine containing `benchmark_index_queries` and its shared libraries.

```bash
python3 experiments/exp-5/scripts/selection/view_selection/verify_drop_index.py \
  /path/to/new-sandbox /path/to/staged-engine
```
