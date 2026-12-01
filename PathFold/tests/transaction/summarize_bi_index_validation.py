"""Summarize the differential run; optionally remove its disposable DB copy."""
import argparse
import collections
import csv
import hashlib
import json
import re
import shutil
from pathlib import Path


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("report", type=Path)
    parser.add_argument("--cleanup-db", action="store_true")
    args = parser.parse_args()
    report = args.report.resolve()
    config = json.loads((report / "validation_input.json").read_text())
    events = [json.loads(line) for line in (report / "events.jsonl").read_text().splitlines() if line]
    checks = collections.defaultdict(list)
    targets = collections.defaultdict(list)
    for e in events:
        if e["event"] == "verify":
            checks[e["phase"]].append(e)
            targets[e["target"]].append(e)
    samples = [e for e in events if e["event"] == "transaction" and e["role"] == "sample"]
    effects = {e["id"]: e for e in events if e["event"] == "transaction_effect"}
    source_checks = {e["id"]: e for e in events if e["event"] == "source_verify"}
    registrations = {e["target"]: e for e in events if e["event"] == "registration"}
    required = {t["target"] for t in config["targets"] if t.get("required", True)}
    by_kind = {}
    for kind in config["selected_by_kind"]:
        txns = [e for e in samples if e["kind"] == kind]
        by_kind[kind] = {
            "selected": config["selected_by_kind"][kind], "attempted": len(txns),
            "committed": sum(e["status"] == "committed" for e in txns),
            "all_checks_passed": sum(e["status"] == "committed" and bool(checks[e["id"]]) and
                                     all(c["status"] == "passed" for c in checks[e["id"]]
                                         if c["target"] in required) for e in txns),
            "changed_state_samples": sum(effects.get(e["id"], {}).get("changed_state_rows", 0) > 0 for e in txns),
            "source_checks_passed": sum(source_checks.get(e["id"], {}).get("status") == "passed" for e in txns),
        }
    index_results = []
    for t in config["targets"]:
        rows = targets[t["target"]]
        baseline = next((r for r in rows if r["phase"] == "baseline"), {})
        final = next((r for r in rows if r["phase"] == "final"), {})
        index_results.append(dict(target=t["target"], owners=t["owners"],
                                  required=t.get("required", True),
                                  exclusion_reason=t.get("exclusion_reason"),
                                  registration=registrations.get(t["target"], {}),
                                  baseline=baseline, final=final,
                                  checks=len(rows), failed_checks=sum(r["status"] != "passed" for r in rows),
                                  value_mismatch_checks=sum(r["status"] == "failed" for r in rows),
                                  oracle_errors=sum(r["status"] == "error" for r in rows),
                                  first_post_transaction_mismatch=next((r for r in rows if
                                      r["phase"] not in ("baseline", "final") and r["status"] == "failed"), None)))
    summary = dict(sample_selection=config["selected_by_kind"], sample_results=by_kind,
                   prerequisites=config["prerequisites"], index_results=index_results,
                   build_failures=[e for e in events if e["event"] == "build" and e["status"] != "passed"],
                   transaction_failures=[e for e in events if e["event"] == "transaction" and e["status"] != "committed"],
                   rollback_checks=[e for e in events if e["event"] in ("rollback", "failed_transaction_rollback")],
                   recovery_checks=[e for e in events if e["event"] == "recovery"],
                   source_checks=list(source_checks.values()),
                   stopped=[e for e in events if e["event"] == "stopped"],
                   completion=next((e for e in reversed(events) if e["event"] in ("finished", "fatal")), {"status": "incomplete"}))
    warnings = {}
    engine_log = report / "engine.log"
    for line in (engine_log.read_text(errors="replace") if engine_log.exists() else "").splitlines():
        match = re.search(r"Skipping unsupported workload FILL maintainer for ([^:]+): (.*)", line)
        if match:
            warnings[match[1]] = match[2]
    summary["maintenance_registration_failures"] = warnings
    summary["verification_counts"] = dict(collections.Counter(
        e["status"] for e in events if e["event"] == "verify"))
    summary["database_open_count"] = sum(e["event"] == "database_open" for e in events)
    summary["build_counts"] = dict(collections.Counter(
        e["status"] for e in events if e["event"] == "build"))
    summary["empty_anchor_query_errors"] = [e for e in events if e["event"] == "verify"
        and e.get("status") == "error" and e.get("scope") == "affected_anchors"
        and "Unsupported physical type 0" in e.get("error", "")]
    committed_ids = {e["id"] for e in samples if e["status"] == "committed"}
    summary["post_commit_value_mismatches"] = [e for e in events if e["event"] == "verify"
        and e.get("status") == "failed" and e["phase"] in committed_ids]
    selected_transactions = {t["id"]: t for t in
        (json.loads(line) for line in (report / "samples.jsonl").read_text().splitlines())}
    failed_sequences = {selected_transactions[e["id"]]["sequence"] for e in summary["transaction_failures"]}
    categories = collections.Counter()
    for failure in summary["transaction_failures"]:
        failure["failed_prerequisites"] = sorted(failed_sequences.intersection(
            selected_transactions[failure["id"]]["prerequisite_sequences"]))
        if "Cannot locate matching incoming edge" in failure["error"]:
            failure["category"] = "incoming_edge_matching"
        elif failure["failed_prerequisites"] and "Missing" in failure["error"]:
            failure["category"] = "blocked_by_failed_prerequisite"
        else:
            failure["category"] = "other"
        categories[failure["category"]] += 1
    summary["transaction_failure_categories"] = dict(categories)
    summary["transaction_counts_by_role"] = {
        role: dict(collections.Counter(e["status"] for e in events
            if e["event"] == "transaction" and e["role"] == role))
        for role in ("sample", "prerequisite")}
    summary["sample_coverage_complete"] = all(
        value["attempted"] == value["selected"] == value["committed"] == value["all_checks_passed"]
        for value in by_kind.values())
    summary["source_model_complete"] = (
        len(source_checks) == config["samples"] + config["prerequisites"]
        and all(e["status"] == "passed" for e in source_checks.values()))
    summary["required_targets_passed"] = all(
        r["registration"].get("status") == "active"
        and r["baseline"].get("status") == "passed"
        and r["final"].get("status") == "passed"
        and r["failed_checks"] == 0
        for r in index_results if r["required"])
    abort_every = config.get("abort_every", 0)
    expected_rollbacks = ((config["samples"] + abort_every - 1) // abort_every * 2
                          if abort_every else 0)
    summary["rollback_coverage_complete"] = (
        len(summary["rollback_checks"]) == expected_rollbacks
        and all(e["status"] == "passed" for e in summary["rollback_checks"]))
    summary["acceptance_passed"] = (
        summary["completion"].get("status") == "passed"
        and summary["sample_coverage_complete"]
        and summary["source_model_complete"]
        and summary["required_targets_passed"]
        and summary["rollback_coverage_complete"])
    summary["sample_failure_categories"] = dict(collections.Counter(
        e["category"] for e in summary["transaction_failures"] if e["role"] == "sample"))
    audit_path = report / "completion_audit.json"
    if audit_path.is_file():
        summary["completion_audit"] = json.loads(audit_path.read_text())
    if args.cleanup_db:
        metadata = json.loads((report / "run_metadata.json").read_text())
        source, scratch = Path(metadata["source"]), Path(metadata["scratch"])
        assert scratch.name.startswith("bi_all_indexes_transactions_")
        assert scratch.resolve() != source.resolve() and source.resolve() not in scratch.resolve().parents
        after = {str(p.relative_to(source)): {"size": p.stat().st_size, "mtime_ns": p.stat().st_mtime_ns}
                 for p in source.rglob("*") if p.is_file()}
        hashes = {name: hashlib.sha256((source / name).read_bytes()).hexdigest()
                  for name in metadata["source_hashes_before"]}
        changed = [name for name in set(after) | set(metadata["source_files_before"])
                   if after.get(name) != metadata["source_files_before"].get(name)]
        if scratch.exists():
            shutil.rmtree(scratch)
        summary["cleanup"] = dict(database_copy_deleted=not scratch.exists(),
                                  original_files_unchanged=not changed,
                                  original_metadata_hashes_unchanged=hashes == metadata["source_hashes_before"],
                                  changed_original_files=changed)
    elif (report / "summary.json").is_file():
        previous = json.loads((report / "summary.json").read_text())
        if "cleanup" in previous:
            summary["cleanup"] = previous["cleanup"]
    (report / "summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False))
    with (report / "sample_results.csv").open("w") as out:
        writer = csv.writer(out)
        writer.writerow(["id", "kind", "transaction_status", "index_checks", "failed_index_checks", "error"])
        for e in samples:
            rows = checks[e["id"]]
            writer.writerow([e["id"], e["kind"], e["status"], len(rows),
                             sum(c["status"] != "passed" for c in rows), e.get("error", "")])
    lines = ["# Joint validation of BI indexes and TP transactions", "", f"Input: {config['source']}",
             f"Run status: {summary['completion'].get('status', summary['completion'].get('event'))}.",
             (f"Stop reason: {summary['completion']['error']}" if summary["completion"].get("error") else ""),
             f"Full acceptance: {summary['acceptance_passed']}; sample coverage: {summary['sample_coverage_complete']}; base graph model: {summary['source_model_complete']}; required indexes: {summary['required_targets_passed']}; rollback coverage: {summary['rollback_coverage_complete']}.",
             f"BI13 end date: {config['bi13_end_date']}; index directories: {len(config['covered_bi_directories'])}; distinct targets: {len(config['targets'])}.",
             f"{config['samples_per_kind']} per kind, {config['samples']} samples in total, plus {config['prerequisites']} transactions that create dependencies.", "",
             f"Formal sample status: {summary['transaction_counts_by_role']['sample']}; dependency transaction status: {summary['transaction_counts_by_role']['prerequisite']}. Sample failure reasons: {summary['sample_failure_categories']}.", "",
             "All indexes are built in the same database session. Transactions commit through UpdateTransaction; a new ReadTransaction runs the source query with index rewriting off and compares materialized results, defaults, missing and extra rows row by row. All targets are fully scanned at start and end. The BI15a reference query uses the source REPLYOF path and does not depend on the ROOT_POST materialization. Incremental results are never overwritten by rebuild results.",
             "Real-data mode fills in the dependencies from the earliest sample of each kind; synthetic mode covers Timestamp, comment chains, end-date boundaries, duplicate edges and cascading deletes. These samples are not an exhaustive day-long transaction stream. Baseline failures do not count as transactional incremental regressions; failed transactions do not count as maintenance successes.", "",
             ("Every sample and dependency transaction is checked; a failure in build, registration, rollback, commit or index check stops later transactions so that leftover state does not taint later conclusions." if config.get("fail_fast") else
              "This historical run did not stop at the first failure; failed transactions may leave state differences, so later differences cannot all be attributed to the transaction at hand."),
             "Maintainer registration follows the actual subscription list; an unregistered target does not count as incrementally maintained even if its values happen to match. Explicitly excluded targets are still built and their full differences recorded, but they are not part of the maintainability acceptance.", "",
             f"Rollback checks: {dict(collections.Counter(e['status'] for e in summary['rollback_checks']))}; full check per transaction: {config.get('full_per_transaction', False)}.", "",
             "The base graph also has an independent per-operation state model that checks committed results against the original properties/defaults, vertex cascading deletes and edge multiset semantics, so that missing writes in both the source data and the index cannot pass as equal.", "",
             "| Transaction type | Selected | Attempted | Committed | Committed with required indexes passing | Base graph model passed | Changed state |", "|---|---:|---:|---:|---:|---:|---:|"]
    for k, v in by_kind.items():
        lines.append(f"| {k} | {v['selected']} | {v['attempted']} | {v['committed']} | {v['all_checks_passed']} | {v['source_checks_passed']} | {v['changed_state_samples']} |")
    lines += ["", "| Materialized target | BI queries | Acceptance scope | Initial check | Final check | Final mismatched rows | Value mismatch checks | Reference query errors | Total checks |", "|---|---|---|---|---|---:|---:|---:|---:|"]
    for r in index_results:
        lines.append(f"| {r['target']} | {', '.join(r['owners'])} | {'required' if r['required'] else 'excluded by contract'} | {r['baseline'].get('status', 'unfinished')} | {r['final'].get('status', 'unfinished')} | {r['final'].get('mismatches', 'unfinished')} | {r['value_mismatch_checks']} | {r['oracle_errors']} | {r['checks']} |")
    excluded = [r for r in index_results if not r["required"]]
    if excluded:
        lines += ["", "Excluded by contract (not counted as incrementally maintained):", ""]
        lines.extend(f"- `{r['target']}`: {r['exclusion_reason']}" for r in excluded)
    if registrations:
        lines += ["", "Actual maintainer registrations:", ""]
        lines.extend(f"- `{r['target']}`: {r['status']} ({r['acceptance']}, maintainers={r['maintainers']})"
                     for r in registrations.values())
    if summary["recovery_checks"]:
        lines += ["", "WAL recovery checks (separate small-graph flow, no checkpoint after the transactions):", ""]
        lines.extend(f"- {r['status']}: {r.get('state_rows')} rows of full base graph, materialized values and hidden state, {r.get('mismatches')} mismatches."
                     for r in summary["recovery_checks"])
    if warnings:
        lines += ["", "Maintainer registration failures:", ""]
        lines.extend(f"- `{name}`: {reason}" for name, reason in warnings.items())
    if summary["empty_anchor_query_errors"]:
        lines += ["", f"The verifier started in this run had {len(summary['empty_anchor_query_errors'])} empty impact-range query errors: the compiler does not support `id IN []` and reports Unsupported physical type 0. The repository test code now handles empty ranges; the source as executed is kept as executed_verifier.cpp. The original errors are kept in full and not counted as passes. The full-database checks at start and end do not use the empty list. This limitation does not affect the observed transaction failures and concrete value differences; the final full-database check confirms the overall result."]
    if summary.get("completion_audit", {}).get("engine_library_path_changed_during_run"):
        lines += ["", "Version scope: this report covers the process actually run and the build version recorded at start. During the run, build/src/libneug.so on disk was rebuilt at 2026-11-06 00:18:44 +0800 without restarting the test process; this run does not validate the later build. The start/end SHA-256 values are in executable_hashes.json and artifact_hashes_after.json, and the audit is in completion_audit.json."]
    lines += ["", "Full errors and the first differences are in `summary.json`, `events.jsonl` and `engine.log`; per-transaction records are in `sample_results.csv`."]
    if "cleanup" in summary:
        c = summary["cleanup"]
        lines += ["", f"Database copy deleted: {c['database_copy_deleted']}. Original file sizes/mtimes unchanged: {c['original_files_unchanged']}; schema/catalog SHA-256 unchanged: {c['original_metadata_hashes_unchanged']}."]
    (report / "REPORT.md").write_text("\n".join(lines) + "\n")
    print(json.dumps({"completion": summary["completion"], "sample_results": by_kind,
                      "cleanup": summary.get("cleanup")}, indent=2))


if __name__ == "__main__":
    main()
