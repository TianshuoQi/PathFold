# Building NeuG for the experiments

Exp1 Part1 uses the configured PathFold Release build. Before an entire SF10 run, use
[`prepare_exp1_part1_neug.py`](../../experiments/exp-1/part1/scripts/prepare_exp1_part1_neug.py)
to record and verify it once. The [Part1 protocol](../../experiments/exp-1/part1/README.md)
describes the configuration and execution order. Query entry points check that the
shared-library and Python-binding hashes match that build.

The NeuG runners use an explicit PathFold Release build. The build must provide `src/libneug.so`, `tools/utils/bulk_loader`, and a Python 3.10 binding in `tools/python_bind/`. Set `neug_build_dir` and the matching runtime package root `neug_root` in the Exp1 machine configuration, and set `build` in the Exp4 machine configuration. The runtime root supplies Python package files and is not used for Git operations. Exp4 reads the source directory recorded by the build's `CMakeCache.txt` when it needs index definitions.

On Python 3.10, install the benchmark's TOML parser dependency before preparing the build.

```bash
python3 -m pip install -r experiments/requirements.txt
python3 -c "import tomli; print(tomli.__version__)"
python3 experiments/exp-1/part1/scripts/prepare_exp1_part1_neug.py \
  --config /path/to/machine.toml
```

The preparation command records hashes of the selected library, loader, and binding. Runtime checks verify those hashes before measurement. Configure build and query threads independently. Static BI experiments use `--skip-fill-maintainers`; index-update experiments retain the maintainers.
