#!/usr/bin/env python3
"""Measure FinBench maintenance / one initial full FILL on independent copies."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time

import run_benchmarks as reports

REPO = Path(__file__).resolve().parents[4]
QUERIES = {6: (1, 1, 1), 7: (2, 2, 4), 9: (3, 3, 4),
           10: (1, 2, 2), 11: (2, 1, 2), 13: (2, 1, 2)}


def sha(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def save(path, data):
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(data, indent=2) + "\n")
    temporary.replace(path)


def source_manifest(source):
    return {str(p.relative_to(source)): [p.stat().st_size, p.stat().st_mtime_ns]
            for name in ("checkpoint", "wal", "schema", "graph.yaml")
            for p in ([source / name] if (source / name).is_file() else (source / name).rglob("*"))
            if p.is_file()}


def verify(query, destination, percentages=(1,)):
    groups, targets, expected_rows = QUERIES[query]
    index = f"finbench_tcr{query}"
    text = (destination / "console.log").read_text()
    assert text.count("BENCHMARK_DB_OPEN ") == text.count("BENCHMARK_DB_CLOSE ") == 1
    assert text.count("BENCHMARK_INDEX_SETUP_BEGIN ") == text.count("Index definition:") == 1
    setup = f"BENCHMARK_INDEX_SETUP_END index={index} ok=1 targets={targets}"
    assert setup in text
    assert re.search(r"^\s*round 1 \(warmup\)", text, re.M).start() > text.index(setup)
    baselines = re.findall(r"^SESSION_FILL_BASELINE target=(\S+) samples=1 seconds=(\S+)$", text, re.M)
    assert len(baselines) == len(dict(baselines)) == targets
    for percentage in percentages:
        assert f"BENCHMARK_POINT_END index={index} percentage={percentage} ok=1 base_restoration_checked=1" in text
    assert not re.search(r"^[EF]\d{8} |mismatches=[1-9]|equal=0|registered=0|RESULT: FAIL", text, re.M)
    restored = re.findall(r"^ROUND_RESTORED group=(\S+) round=(\d+) equal=1$", text, re.M)
    # Round numbers restart at each percentage. Validate each point separately.
    assert len(restored) == groups * 4 * len(percentages)
    samples = re.findall(r"SAMPLE_PREFIX group=(\S+) variant=(\d+) percentage=(\S+) population=(\d+) selected=(\d+) original_population=1", text)
    assert len(samples) == groups * len(percentages)
    for _, _, percentage, population, selected in samples:
        assert float(percentage) in percentages
        assert int(selected) == min(int(population), max(1, int(int(population) * float(percentage) / 100)))
    rows = []
    log_hashes = {}
    for percentage in percentages:
        log = destination / "raw.log" if len(percentages) == 1 else destination / "raw" / str(percentage) / f"{index}_{percentage}pct.log"
        point = log.read_text()
        restored_point = re.findall(r"^ROUND_RESTORED group=(\S+) round=(\d+) equal=1$", point, re.M)
        assert len(restored_point) == len(set(restored_point)) == groups * 4
        parsed = reports.parse_log(log, percentage)
        assert len(parsed) == expected_rows
        rows.extend(parsed)
        log_hashes[str(percentage)] = sha(log)
    initial = {}
    for row in rows:
        assert row.index == index and row.measured_rounds == 3 and row.percentage in percentages
        fill = row.means["hot_fill_internal_execution"]
        assert fill > 0 and row.fill_target in dict(baselines)
        assert initial.setdefault(row.fill_target, fill) == fill
        for operation in ("delete", "insert"):
            measured = row.means[f"{operation}_maintenance"] / fill * 100
            reported = row.maintenance_to_hot_fill_internal_execution_percent[operation]
            # SUMMARY durations have six decimals; the ratio is computed
            # from the unrounded measurements by the C++ driver.
            assert abs(measured - reported) <= max(0.005, 0.0002 / fill)
    reports.write_results_csv(rows, destination / "benchmark_results.csv")
    return rows, dict(validated=True, percentages=list(percentages), initial_fill_targets=targets,
                      setups=1, warmups=1, measurements=3,
                      round_restoration_checks=len(restored), samples=samples,
                      raw_log_sha256=log_hashes)


def run(args):
    output, source = args.output.resolve(), args.source.resolve()
    superseded = output.parent / "superseded.json"
    if superseded.exists():
        pending = json.loads(superseded.read_text())
        if set(args.queries).intersection(pending.get("queries", [])):
            raise RuntimeError("Unstarted query session superseded by a newer queued candidate")
    if output.exists():
        raise RuntimeError("Use a new output directory; previous results are preserved")
    original = source_manifest(source)
    if not original:
        raise RuntimeError("Missing source database")
    engine = args.build_dir / "src/libneug.so"
    if args.sf1_source:
        args.validation.mkdir(parents=True, exist_ok=True)
        record_path = args.validation / "sf1-run.json"
        if record_path.exists():
            raise RuntimeError("Use a fresh validation directory")
        args.work_root.mkdir(parents=True, exist_ok=True)
        work = Path(tempfile.mkdtemp(prefix="finbench-sf1-verify-", dir=args.work_root))
        database = work / "finbench-sf1"
        evidence = dict(source=str(args.sf1_source.resolve()), database=str(database),
                        engine_sha256=sha(engine), commands=[], results=[])
        save(record_path, evidence)
        subprocess.run(["cp", "-a", "--sparse=always", "--reflink=auto",
                        str(args.sf1_source.resolve()), str(database)], check=True)
        for query in args.queries:
            command = [str(args.build_dir / f"tests/inc/finbench/tcr{query}/verify_finbench_tcr{query}"),
                       str(database), "16"]
            evidence["commands"].append(command)
            save(record_path, evidence)
            print(f"Validating TCR{query} SF1 (16% sample)", flush=True)
            with (args.validation / f"sf1-tcr{query}.log").open("w") as log:
                result = subprocess.run(command, cwd=REPO, stdout=log, stderr=subprocess.STDOUT)
            evidence["results"].append(dict(query=query, exit_code=result.returncode))
            save(record_path, evidence)
            if result.returncode or sha(engine) != evidence["engine_sha256"]:
                raise RuntimeError(f"TCR{query} SF1 failed or engine changed; preserve its copy")
        shutil.rmtree(work)
        evidence["database_removed"] = True
        save(record_path, evidence)
    evidence = json.loads((args.validation / "sf1-run.json").read_text())
    if evidence["engine_sha256"] != sha(engine):
        raise RuntimeError("SF1 validation belongs to a different engine")
    for query in args.queries:
        groups, _, _ = QUERIES[query]
        text = (args.validation / f"sf1-tcr{query}.log").read_text()
        if f"Correctness summary for finbench_tcr{query}: {groups}/{groups} mutation groups passed" not in text:
            raise RuntimeError(f"Missing successful SF1 validation for TCR{query}")
    output.mkdir(parents=True)
    release = (args.release_root.resolve() / output.name) if args.release_root else output / "release"
    release.mkdir(parents=True)
    if args.release_root:
        (output / "release").symlink_to(release, target_is_directory=True)
    inputs = {"libneug.so": engine}
    for query in args.queries:
        index = f"finbench_tcr{query}"
        inputs[f"bench_{index}"] = reports.executable_path(args.build_dir, index)
        definition = REPO / f"tests/inc/index/finbench/tcr{query}/index.cypher"
        if definition.read_bytes() != (args.reference / f"tcr{query}/index.cypher").read_bytes():
            raise RuntimeError(f"TCR{query} definition differs from Exp1")
        inputs[f"tcr{query}.cypher"] = definition
        inputs[f"sf1-tcr{query}.log"] = args.validation / f"sf1-tcr{query}.log"
    for name, path in inputs.items():
        shutil.copy2(path, release / name)
    frozen = {name: sha(release / name) for name in inputs}
    save(release / "manifest.json", frozen)
    for name in ("run_finbench_1pct.py", "run_benchmarks.py", "exp1_catalog.py"):
        shutil.copy2(Path(__file__).parent / name, release / name)
    # A queued frozen engine may run after the working tree has advanced.
    # Its source evidence must come from build time, not measurement time.
    if args.source_patch:
        shutil.copy2(args.source_patch, release / "working-tree.patch")
    else:
        (release / "working-tree.patch").write_bytes(subprocess.check_output(["git", "diff"], cwd=REPO))
    save(output / "source-manifest.json", original)
    protocol = dict(dataset="SF10", queries=args.queries, percentages=args.percentages,
                    update_percentage=args.percentages[0] if len(args.percentages) == 1 else None,
                    threads=24, warmups=1, measurements=3, profiling=args.profile,
                    numerator="maintenance callback plus deferred source refresh",
                    denominator="initial full FILL internal execution for the same target",
                    fills_between_updates=0, source=str(source), engine_sha256=frozen["libneug.so"])
    save(output / "protocol.json", protocol)
    environment = os.environ.copy()
    for name in list(environment):
        if name.startswith(("NEUG_TEST_", "NEUG_DISABLE_")) or name in (
                "NEUG_INC_MUTATIONS", "NEUG_FILL_MAINTENANCE_PROFILE", "NEUG_VALIDATE_CSR_EDGE_SAMPLE"):
            environment.pop(name)
    environment.update(LD_LIBRARY_PATH=str(release), NEUG_INC_SESSION="1", NEUG_INC_SKIP_CORRECTNESS="1")
    if args.profile:
        environment["NEUG_FILL_MAINTENANCE_PROFILE"] = "1"
    args.work_root.mkdir(parents=True, exist_ok=True)
    all_rows = []
    for query in args.queries:
        index = f"finbench_tcr{query}"
        destination = output / f"tcr{query}"
        destination.mkdir()
        work = Path(tempfile.mkdtemp(prefix=f"finbench-1pct-tcr{query}-", dir=args.work_root))
        database = work / "finbench-sf10"
        database.mkdir()
        raw = destination / "raw.log" if len(args.percentages) == 1 else destination / "raw"
        command = [str(release / f"bench_{index}"), str(database), ",".join(map(str, args.percentages)), "4", str(raw)]
        record = dict(command=command, working_database=str(database), console_log=str(destination / "console.log"),
                      engine_sha256=frozen["libneug.so"], executable_sha256=frozen[f"bench_{index}"], validated=False)
        save(destination / "run.json", record)
        print(f"Preparing TCR{query} SF10 independent copy: {database}", flush=True)
        subprocess.run(["cp", "-a", "--sparse=always", "--reflink=auto",
                        *[str(source / name) for name in ("checkpoint", "wal", "schema", "graph.yaml")], str(database)], check=True)
        start, last, peak = time.monotonic(), 0.0, 0
        with (destination / "console.log").open("w") as log:
            process = subprocess.Popen(command, cwd=REPO, env=environment, stdout=log, stderr=subprocess.STDOUT)
            record["pid"] = process.pid
            save(destination / "run.json", record)
            try:
                while process.poll() is None:
                    try:
                        status = Path(f"/proc/{process.pid}/status").read_text()
                        match = re.search(r"VmRSS:\s+(\d+)", status)
                        if match:
                            peak = max(peak, int(match[1]))
                    except FileNotFoundError:
                        pass
                    if time.monotonic() - last >= 30:
                        print(f"TCR{query}: elapsed={time.monotonic()-start:.0f}s peak_rss={peak/1048576:.2f}GiB", flush=True)
                        last = time.monotonic()
                    time.sleep(2)
            except BaseException:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
                raise
        record.update(exit_code=process.returncode, elapsed_seconds=time.monotonic()-start, peak_rss_kib=peak,
                      source_unchanged=source_manifest(source) == original)
        save(destination / "run.json", record)
        if process.returncode or not record["source_unchanged"]:
            raise RuntimeError(f"TCR{query} failed; preserve its copy and logs")
        if any(sha(release / name) != value for name, value in frozen.items()):
            raise RuntimeError("Frozen inputs changed")
        for q in args.queries:
            if sha(REPO / f"tests/inc/index/finbench/tcr{q}/index.cypher") != frozen[f"tcr{q}.cypher"]:
                raise RuntimeError("Index definition changed during measurement")
        rows, verification = verify(query, destination, args.percentages)
        all_rows.extend(rows)
        reports.write_results_csv(all_rows, output / "benchmark_results.csv")
        # Remove only the successful temporary copy created by this runner.
        shutil.rmtree(work)
        record.update(validated=True, database_removed=True)
        save(destination / "run.json", record)
        save(destination / "verification.json", verification)
        print(f"TCR{query}: {args.percentages}% measurements verified", flush=True)
    save(output / "verification.json", dict(validated=True, rows=len(all_rows), **protocol))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--work-root", type=Path, required=True)
    parser.add_argument("--validation", type=Path, required=True)
    parser.add_argument("--sf1-source", type=Path, help="Validate on a new SF1 copy before measuring")
    parser.add_argument("--queries", nargs="+", type=int, choices=list(QUERIES), default=list(QUERIES))
    parser.add_argument("--source-patch", type=Path, help="Working-tree patch frozen with the measured engine")
    parser.add_argument("--percentages", nargs="+", type=int, default=[1], help="Measured update percentages in one DB/FILL session")
    parser.add_argument("--profile", action="store_true", help="Diagnostic stage timing; keep separate from final measurements")
    parser.add_argument("--release-root", type=Path, help="Optional data-disk directory for frozen binaries")
    parser.add_argument("--build-dir", type=Path, default=REPO / "build_inc_release")
    parser.add_argument("--reference", type=Path, default=Path(os.environ.get("PATHFOLD_EXPERIMENT_DOCS", "PathFold-experiment-docs")) / "NeuG/queries/index/finbench")
    arguments = parser.parse_args()
    if len(set(arguments.queries)) != len(arguments.queries):
        parser.error("Queries must be distinct")
    if len(set(arguments.percentages)) != len(arguments.percentages) or any(p < 1 or p > 100 for p in arguments.percentages):
        parser.error("Percentages must be distinct integers in [1,100]")
    try:
        run(arguments)
    except BaseException as error:
        if arguments.output.is_dir():
            save(arguments.output / "failure.json", dict(error=str(error)))
        raise
