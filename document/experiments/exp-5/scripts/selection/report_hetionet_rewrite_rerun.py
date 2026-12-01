"""Publish the completed Hetionet rewrite rerun from independently checked files.

Reads archived JSON only. Does not execute queries or alter measurement results.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_RUN = ROOT / 'selection/runs/hetionet-rewrite-rerun-2026-11-05'
DEFAULT_DOC = ROOT / 'selection/docs/hetionet-rewrite-rerun-results-2026-11-05.md'
METHODS = ('plan-approx', 'plan-exact', 'frequency-first', 'single-gain-density')
LABELS = {'plan-approx': 'approximation', 'plan-exact': 'OPT (finite cost model)',
          'frequency-first': 'frequency-first', 'single-gain-density': 'single-gain / space density'}
BUDGETS = (0, 2_000_000, 8_000_000, 32_000_000, 128_000_000)


def read(path):
    return json.loads(Path(path).read_text())


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def require(condition, message):
    if not condition:
        raise ValueError(message)


def link(label, target, destination):
    return '[' + label + '](' + os.path.relpath(target, destination.parent) + ')'


def grid(rows, formatter):
    lines = ['| Budget (decimal MB) | Approximation | OPT (finite cost model) | Frequency-first | Single-gain / space density |',
             '| ---: | ---: | ---: | ---: | ---: |']
    for budget in BUDGETS:
        lines.append('| ' + f'{budget / 1e6:g}' + ' | ' + ' | '.join(
            formatter(rows[(budget, method)]) for method in METHODS) + ' |')
    return lines


def render(destination, root, current, old, completion, audit, model, cases, semantic):
    cfg = current['configuration']
    rows = {(row['budget_bytes'], row['method']): row for row in current['results']}
    previous = {(row['budget_bytes'], row['method']): row for row in old['results']}
    source, prior = Path(cfg['source_campaign']), Path(cfg['source_final_round'])
    lnk = lambda label, path: link(label, path, destination)
    baseline = current['baseline_weighted_total_ms'] / 1000
    previous_baseline = old['baseline_weighted_total_ms'] / 1000
    baseline_delta = 100 * (baseline / previous_baseline - 1)
    lines = ['**Hetionet automatic indexes: budget experiment after the consecutive implicit-rewrite fix (2026-11-05)**', '',
        f'**{completion["rows"]}/20 configurations passed** in this round. For each configuration, the 26 original queries match the index-free baseline of the same engine and the historical index-free results in '
        'row count, typed result hash and schema hash; the historically measured billed space of every configuration is still within budget. '
        'This round keeps the already correct candidates, space calibration, selections and materialized data, and remeasures the execution time of the fixed rewriter.', '',
        'The table below gives the **frequency-weighted simulated total time of 100,000 requests, in seconds; lower is better**. '
        'It uses the same 26 original queries and request frequencies; each query is warmed up once and timed 5 times, the timing median is taken, '
        'and `Σ(count × median_ms) / 1000` is computed. The index-free baseline and all index configurations use the same frozen engine; '
        'the database uses one worker thread, and configurations run serially. Index construction time is kept separately and not counted as query time.', '']
    lines += grid(rows, lambda row: f'{row["weighted_total_seconds"]:,.3f}')
    plot_png = root / 'plots/hetionet-implicit-budget.png'
    plot_svg = root / 'plots/hetionet-implicit-budget.svg'
    if plot_png.exists() and plot_svg.exists():
        lines += ['', '!' + lnk('Budget versus frequency-weighted total time, and speedup over the new baseline', plot_png), '',
            lnk('SVG vector figure', plot_svg) + ' for zooming or export.']
    winners = []
    for budget in BUDGETS[1:]:
        best = min((rows[(budget, method)] for method in METHODS), key=lambda row: row['weighted_total_seconds'])
        label = 'OPT' if best['method'] == 'plan-exact' else LABELS[best['method']]
        winners.append(f'{budget / 1e6:g} MB: {label}, {best["weighted_total_seconds"]:.3f} s')
    freq_2 = rows[(2_000_000, 'frequency-first')]['weighted_total_seconds']
    density_32 = rows[(32_000_000, 'single-gain-density')]['weighted_total_seconds']
    density_128 = rows[(128_000_000, 'single-gain-density')]['weighted_total_seconds']
    lines += ['', 'By the median-weighted total times recorded in this round: ' + '; '.join(winners) + '.', '',
        '**After the consecutive rewrite fix, some configurations still regress.** '
        f'2 MB frequency-first takes {freq_2:,.3f} s, {freq_2 / baseline:.3f} times the index-free baseline of the same round; '
        f'the density plan grows from {density_32:.3f} s at 32 MB to {density_128:.3f} s at 128 MB. '
        'All these configurations pass result validation, but they cannot be called performance optimizations; a larger budget or more valid indexes do not guarantee a monotone decrease in actual latency.']
    lines += ['', f'The index-free baseline of this round is **{baseline:,.3f} s (about {baseline / 3600:.2f} hours)**; '
        f'the old round took {previous_baseline:,.3f} s, a baseline change of {baseline_delta:+.2f}%. '
        'These hours come from frequency weighting; they are not the wall-clock time of actually running 100,000 requests one by one, nor concurrent throughput.', '',
        'The index counts and historically measured billed space of each configuration follow; each cell is **indexes / MB**.']
    lines += [''] + grid(rows, lambda row: f'{row["selected_count"]} / {row["actual_storage_bytes"] / 1e6:.3f}')
    lines += ['', 'The space data reuse the billing records of the previous round with completed materialization: the per-file positive '
        'allocated-block growth of each index built on the normalized index-free database, plus a 4 KiB metadata reservation per DDL statement. '
        'It is not process memory, nor the disk use of all experiment copies, nor a measurement rebuilt in this round. '
        'Each materialized database first has its historical file snapshot verified, is then copied to an independent copy for this round and opened read-only; the snapshot is checked again before and after timing. '
        '`selection_wall_seconds` and `build_wall_seconds` also keep the old round evidence; only query times are remeasured.', '',
        f'The 20 budget/method combinations correspond to **{completion["unique_configurations"] - 1} non-empty index sets and 1 index-free baseline**. '
        'The approximation uses one set at each of 8, 32 and 128 MB, and so does OPT, '
        'so they share the corresponding new samples within this round; the four methods share the new baseline at zero budget. No timing samples of the old engine are reused.', '',
        'The four methods are defined as in the old round:', '',
        '| Method | Selection rule |', '| --- | --- |',
        '| Approximation | bundle greedy, selecting index combinations by the marginal benefit of complete query plans |',
        '| OPT | exact solution over the same finite candidates, complete plans, estimated costs and space prices |',
        '| Frequency-first | sorted by the total request frequency of the queries an index serves directly; items that do not fit are skipped |',
        '| Single-gain / space density | each query counted once; the total benefit of the complete plans an index enables / its space; fixed order, items that do not fit are skipped |', '',
        f'This round recompiled **{model["planner_jobs"]:,} model jobs** with the current engine, '
        f'including {model["baseline_jobs"]} baselines and {model["complete_plan_jobs"]:,} complete plans. '
        'Plan records, estimated costs, objective costs and output contracts changed in 0 cases; the schema, statistics, '
        '258 candidates, frequencies, space calibration and 20 selection objectives are unchanged. '
        'So the `OPTIMAL` and strictly-better-objective `INFEASIBLE` certificates of the five OPT budgets are kept, without regenerating candidates or re-solving. '
        'Model validation only compiles metadata and runs no database queries. See '
        + lnk('model validation', root / 'model-validation/report.json') + ' and '
        + lnk('selections and certificates', root / 'selections/selection-summary.json') + '.', '',
        '**OPT still means only the optimal selection of this finite estimated model; it does not guarantee optimal measured milliseconds.** '
        'The production rewriter may choose another semantically valid physical plan within the same selected set; '
        'model row work is not actual execution time either. Measured results were not fed back into this round of selection.', '',
        'Some key comparisons with the old final space-calibration round follow; times are simulated total seconds of 100,000 requests, '
        'and "old / new" is the ratio of observed times. The two rounds did not run in identical environments with identical baselines, '
        'so not every change can be attributed to a single code change.', '',
        '| Budget (MB) | Method | Old round (s) | This round (s) | Old / new |',
        '| ---: | --- | ---: | ---: | ---: |']
    comparisons = [(2_000_000, 'plan-approx'), (2_000_000, 'plan-exact'), (2_000_000, 'frequency-first')]
    comparisons += [(8_000_000, method) for method in METHODS]
    comparisons += [(128_000_000, 'single-gain-density')]
    for key in comparisons:
        a, b = previous[key], rows[key]
        lines.append(f'| {key[0] / 1e6:g} | {LABELS[key[1]]} | {a["weighted_total_seconds"]:,.3f} | '
            f'{b["weighted_total_seconds"]:,.3f} | {a["weighted_total_seconds"] / b["weighted_total_seconds"]:.3f}× |')
    frequency_row = rows[(2_000_000, 'frequency-first')]
    previous_frequency_row = previous[(2_000_000, 'frequency-first')]
    frequency_data = read(Path(frequency_row['configuration_path']) / 'measurements/validated.json')
    previous_frequency_data = read(Path(previous_frequency_row['configuration_path']) / 'measurements/validated.json')
    # Use the actual query IDs rather than relying on a short-name spelling.
    slow_queries = [qid for qid in frequency_data['queries'] if qid.startswith(('4-01-', '4-02-'))]
    increase = sum((frequency_data['queries'][qid]['median_ms'] - previous_frequency_data['queries'][qid]['median_ms'])
                   * frequency_data['queries'][qid]['count'] / 1000 for qid in slow_queries)
    total_increase = frequency_row['weighted_total_seconds'] - previous_frequency_row['weighted_total_seconds']
    lines += ['', f'Q4-01 and Q4-02 together explain {increase / total_increase * 100:.2f}% of the time increase of 2 MB frequency-first over the old round. '
        f'The actual new plan reads a one-hop COUNT derived index on top of the large paths that still have to be expanded, '
        'adding endpoint recovery, count property reads and multiplication; this one-sided replacement does not get the row reduction of multi-hop pre-aggregation. '
        'This is a concrete link between plan structure and timing; the actual costs have not yet been broken down with executor PROFILE.']
    performance_document = root / 'performance-regression-analysis.md'
    if performance_document.exists():
        lines += ['', 'The causes also include the difference between model selection and production plan choice: the model of the 2 MB frequency plan '
            'falls back to the original query on Q4-01/Q4-02, while the production rewriter keeps applying matching indexes; repeated rewriting currently does not stop by cost. '
            'The main regression of the 128 MB density plan over 32 MB comes from Q3-03/Q4-01: the actual plan changes from one NODE count property '
            'with a residual ASSOCIATES edge and a single-property SUM to a Gene scan with filtering and the product of two NODE count properties. '
            'The difference between 8 MB OPT and the density plan also comes mainly from the actual plans of these two queries. '
            'The remaining gap therefore has a concrete basis in the execution plans and cannot be inferred from catalog size or compilation cost alone.', '',
            'Per-query contributions, actual plans and full scope are in the '
            + lnk('regression analysis', performance_document) + '.']
    lines += ['', 'The actual changes at 8 MB of Q4-02 and Q4-03, which previously exposed the COUNT combination gap, follow. '
        '"Referenced candidates" come from the logical plan names after opening the real database catalog and count distinct candidates; '
        'an index applied several times still counts once, and this is not physical read tracing in the executor.', '',
        '| Method | Query | Old median (ms) | New median (ms) | Old referenced candidates → new referenced candidates |',
        '| --- | --- | ---: | ---: | ---: |']
    for case in sorted(cases, key=lambda value: (METHODS.index(value['method']), value['query_id'])):
        lines.append(f'| {LABELS[case["method"]]} | {case["query_id"]} | {case["old_median_ms"]:.6f} | '
            f'{case["new_median_ms"]:.6f} | {len(case["old_used_candidates"])} → {len(case["new_used_candidates"])} |')
    comparison = audit['plan_comparison']
    lines += ['', 'Full original queries, old/new logical plans, actually referenced candidates, index statements and five timings are saved in the '
        + lnk('Q4 plan comparison', root / 'q4-plan-comparison.json') + '. '
        f'Of all {comparison["unique_comparisons"]} independent configuration/query comparisons, '
        f'{comparison["logical_plan_changed"]} changed the logical plan text and '
        f'{comparison["used_candidate_set_changed"]} changed the referenced candidate set; '
        f'{comparison["baseline_plan_changes"]} index-free baseline plan texts changed. '
        'Text change counts locate phenomena and cannot alone prove semantics or execution performance. See the '
        + lnk('per-plan comparison', root / 'plan-changes.json') + '.', '',
        'The correctness conclusions of this round come from actual execution samples: '
        f'**{audit["unique_query_measurements"]} independent configurations/queries, '
        f'{audit["samples"]["warmup"]} warm-up and {audit["samples"]["timed"]:,} timed runs, '
        f'{audit["total_samples"]:,} samples in total, all passed**. '
        'Every sample is stable and matches the current and historical index-free results in row count, typed result hash and schema hash; '
        'public result column names and types also match. An independent audit recomputed the medians, frequency-weighted total times, mean times and speedups from the five saved times, '
        'and checked the actual READY sets, original query texts, rewrite environment, cache identity of the new engine, budgets and materialization sources. '
        'The runner saves result hashes, not full result rows, so the independent audit checks hash tuples and did not recompute SHA-256 from raw values. '
        'See the ' + lnk('independent audit', root / 'independent-audit.json') + '.', '',
        'The earlier per-binding static semantic check provides another layer of evidence: '
        f'{semantic["plan_count"]:,} enumerated plans, {semantic["unique_query_catalog_count"]:,} distinct query/index catalog combinations and '
        f'{semantic["unique_observed_rewrite_steps"]:,} actual index applications all passed, including the '
        f'{semantic["previously_residual_count"]:,} residual source relationship plans that were pending proof. '
        'The proof checks each actual binding and the full source graph expansion, requires the source relationships consumed by each use to be disjoint, and requires every step to remain equivalent to the original query. '
        'Its scope is the verified mandatory, no-original-predicate, WALK, global COUNT queries and complete unique-key count indexes, '
        'and it conservatively requires non-negative INT64 intermediate results to be representable. '
        'That proof compiled catalogs with the finite index subsets of the time; the actual plans of the complete selected sets of this round have no new per-relationship UID static proof, '
        'so the conclusion for the actual plans of this round is limited to sample result equivalence on the current database snapshot. See the '
        + lnk('per-binding semantic check', ROOT / 'selection/runs/hetionet-bound-semantics-2026-11-05/README.md') + '.', '',
        'This round ran on a shared AMD Ryzen 9 7900X host; build jobs ran during collection, and memory and I/O pressure were recorded. '
        'Each configuration ran serially with the median of five timings, but no multi-round randomly interleaved measurement or confidence interval analysis was done. '
        'Small differences in performance ranking should keep this limitation in mind and do not show that any selection method is always faster. The machine and concurrent job records are in the '
        + lnk('runtime environment', root / 'environment-during-baseline.json') + '.', '',
        'After timing started, the model certificate validation report added a stricter check of the five certificates; '
        'the original frozen report and manifest are kept, and this evidence revision is recorded separately. The engine, model, index definitions, selections and timing samples did not change; '
        'the independent audit checked the before/after hashes of the single revision. See the '
        + lnk('evidence revision record', root / 'evidence-amendment.json') + '.', '',
        'Entry points for review:', '',
        '- ' + lnk('per-configuration JSON of this round', root / 'results.json') + ', '
        + lnk('CSV', root / 'results.csv') + ', ' + lnk('completion marker', root / 'measurement-complete.json') + '.',
        '- ' + lnk('per-query CSV (520 rows)', root / 'query-results.csv') + ', '
        + lnk('new baseline samples', root / 'baseline/validated.json') + ', '
        + lnk('original queries and frequencies', root / 'workload.json') + '.',
        '- ' + lnk('frozen engine', root / 'engine/snapshot.json') + ', '
        + lnk('reuse manifest', root / 'reuse-manifest.json') + ', '
        + lnk('per-sample file digests', root / 'audited-sample-files.json') + '.',
        '- ' + lnk('old final space-calibration round', prior / 'results.json') + ', '
        + lnk('native DDL/FILL definitions', source / 'plans/native-builds.json') + ', '
        + lnk('old index scripts by budget and method', prior / 'indexes') + '.', '',
        'The archive audit after completion and the generation of this document run no database queries:', '', '```bash',
        'python3 selection/runs/hetionet-rewrite-rerun-2026-11-05/audit_results.py',
        'python3 -m selection.report_hetionet_rewrite_rerun \\',
        '  --root selection/runs/hetionet-rewrite-rerun-2026-11-05', '```', '']
    return '\n'.join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=DEFAULT_RUN)
    parser.add_argument('--document', type=Path, default=DEFAULT_DOC)
    args = parser.parse_args(argv)
    root, document = args.root.resolve(), args.document.resolve()
    for name in ('measurement-complete.json', 'independent-audit.json', 'q4-plan-comparison.json'):
        require((root / name).is_file(), 'Completed measurements and independent audit required: ' + name)
    current, completion, audit, model, cases = [read(root / name) for name in
        ('results.json', 'measurement-complete.json', 'independent-audit.json',
         'model-validation/report.json', 'q4-plan-comparison.json')]
    require(all(value['status'] == 'passed' for value in (completion, audit, model)),
            'Measurement, audit and model validation must all pass before publication')
    require(len(current['results']) == 20 and len(cases) == 6
            and {(row['budget_bytes'], row['method']) for row in current['results']}
            == {(budget, method) for budget in BUDGETS for method in METHODS}, 'Incomplete result grid')
    require(completion['rows'] == audit['validated_groups'] == 20
            and completion['engine_digest'] == audit['engine_digest'] == current['configuration']['engine_digest'],
            'Publication inputs refer to different experiments')
    for name, expected in audit['artifact_sha256'].items():
        require(sha(root / name) == expected, 'Audited artifact changed: ' + name)
    prior = Path(current['configuration']['source_final_round'])
    old = read(prior / 'results.json')
    semantic_path = ROOT / 'selection/runs/hetionet-bound-semantics-2026-11-05/summary.json'
    semantic = read(semantic_path)
    require(semantic['status_counts'] == {'proved_under_checked_count_contracts': semantic['plan_count']},
            'Prior static semantic proof is incomplete')
    destinations = [document, root / 'README.md']
    for destination in destinations:
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(render(destination, root, current, old, completion, audit, model, cases, semantic))
    navigation = ROOT / 'selection/README.md'
    text = navigation.read_text()
    new_line = '| [Hetionet remeasurement after the consecutive rewrite fix](docs/hetionet-rewrite-rerun-results-2026-11-05.md) | 0/2/8/32/128 MB, four methods, new same-engine baseline and all-new timings, reused old materializations and independent audit |'
    anchor = '| [Hetionet four-method budget experiment]'
    if new_line not in text:
        require(anchor in text, 'Cannot locate Hetionet navigation entry')
        text = text.replace(anchor, new_line + '\n' + anchor, 1)
        navigation.write_text(text)
    historical_document = ROOT / 'selection/docs/hetionet-implicit-budget-results-2026-11-04.md'
    note = '**Update: the new timings after the consecutive implicit-rewrite fix are in the [2026-11-05 remeasurement](hetionet-rewrite-rerun-results-2026-11-05.md). The old engine results and the combined-rewrite limits of that time are kept below and must not be used as performance conclusions for the current engine.**\n\n'
    historical_text = historical_document.read_text()
    if not historical_text.startswith(note):
        historical_document.write_text(note + historical_text)
    inputs = [root / name for name in ('results.json', 'measurement-complete.json', 'independent-audit.json',
        'model-validation/report.json', 'q4-plan-comparison.json')] + [prior / 'results.json', semantic_path, Path(__file__)]
    inputs += [root / name for name in ('performance-regression-analysis.json', 'performance-regression-analysis.md')
               if (root / name).exists()]
    inputs += [root / 'plots' / name for name in ('hetionet-implicit-budget.png', 'hetionet-implicit-budget.svg')
               if (root / 'plots' / name).exists()]
    record = {'status': 'passed', 'opens_database': False, 'executes_queries': False,
        'input_sha256': {str(path): sha(path) for path in inputs},
        'output_sha256': {str(path): sha(path) for path in destinations + [navigation, historical_document]}}
    (root / 'documentation-generation.json').write_text(json.dumps(record, ensure_ascii=False, indent=2) + '\n')
    print(json.dumps({'status': 'passed', 'documents': [str(path) for path in destinations]}, ensure_ascii=False))


if __name__ == '__main__':
    main()
