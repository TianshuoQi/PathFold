# Exp4 scripts

[run_index_updates.py](run_index_updates.py) validates the configured engine and inputs, builds the runner, measures updates and verifies results. The `runner-1plus1/`, `runner-bi4/` and `runner-special/` directories contain drivers for separate one-warmup/one-measurement protocols. See the [protocol](../README.md) for configuration, commands and timing boundaries.

The supplementary drivers read the NeuG source path from the supplied build’s CMake cache. Pass `--engine-source /path/to/neug` for a relocated build. Their individual help lists the update percentages and sample counts.
