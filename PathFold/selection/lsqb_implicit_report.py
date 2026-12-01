"""Audit and report the LSQB original-query experiment from saved artifacts.

This module never runs queries, selects indexes, or changes measured evidence.
Publication requires all forty cases, exact certificates and aligned costs.
"""
import argparse
from collections import Counter
import csv
from fractions import Fraction as F
import hashlib
import json
import math
import os
from pathlib import Path
import statistics


BUDGETS = (0, 2000000, 8000000, 32000000, 128000000)
LABELS = {'plan-approx': 'approximation', 'plan-exact': 'OPT',
          'frequency-first': 'frequency-first', 'single-gain-density': 'single-gain / space density'}
HISTORIES = ('uniform', 'hotspot')
QUERY_IDS = {'q' + str(i) for i in range(1, 10)}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def sha(path):
    value = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            value.update(block)
    return value.hexdigest()


def digest(value, compact=False):
    options = {'sort_keys': True}
    if compact:
        options['separators'] = (',', ':')
    return hashlib.sha256(json.dumps(value, **options).encode()).hexdigest()


def equal_number(left, right):
    return math.isclose(float(left), float(right), rel_tol=1e-12, abs_tol=1e-8)


def model_cost(query, selected):
    return min([F(str(query['baseline_cost']))] + [F(str(p['cost']))
        for p in query['plans'] if set(p['requires']) <= set(selected)])


def verify_samples(observation, raw_query, oracle):
    samples = raw_query['samples']
    require(samples == observation['samples'] and len(samples) == 6 and
            [s['phase'] for s in samples] == ['warmup'] + ['timed'] * 5,
            'Expected one warmup and five unchanged timed samples')
    require(observation['signature'] == oracle['signature'] and
            observation['columns'] == raw_query['columns'] == oracle['columns'] and
            observation['types'] == raw_query['types'] == oracle['types'],
            'Output names, types or signatures differ from baseline')
    for sample in samples:
        require(sample['ok'] is True and math.isfinite(sample['elapsed_ms']) and
                sample['elapsed_ms'] >= 0 and
                [sample['row_count'], sample['result_sha256'], sample['schema_sha256']] == oracle['signature'],
                'Sample failed, has invalid time, or differs from the baseline result')
    median = statistics.median(s['elapsed_ms'] for s in samples if s['phase'] == 'timed')
    require(equal_number(median, observation['median_ms']), 'Saved median differs from timed samples')
    return median


def verify_optimum(selection, gain):
    stats, certificate = selection['statistics'], selection['certificate']
    require(selection['optimal'] is True and selection['optimal_for_supplied_plans'] is True and
            stats['status'] == 'OPTIMAL' and stats['strict_improvement_status'] == 'INFEASIBLE' and
            certificate['strict_improvement_status'] == 'INFEASIBLE', 'Incomplete OPT certificate')
    require(F(str(selection['upper_bound'])) == gain and F(str(selection['absolute_gap'])) == 0 and
            F(str(selection['relative_gap_to_upper_bound'])) == 0 and
            F(certificate['integer_objective']) / F(certificate['objective_scale']) == gain,
            'OPT bound, gap or exact objective scaling is inconsistent')
    require(stats['coefficient_rounding'] is False and F(str(stats['relative_gap_limit'])) == 0 and
            F(str(stats['absolute_gap_limit'])) == 0 and 'status: OPTIMAL' in stats['response'] and
            'status: INFEASIBLE' in stats['strict_improvement_response'], 'Inexact solver configuration')


class Audit:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.hashes, self.query_rows, self.search_limits = {}, [], []
        self.cached = {}

    def load(self, path):
        path = Path(path)
        self.hashes[str(path)] = sha(path)
        return json.loads(path.read_text())

    def check_hashes(self, mapping):
        for path, expected in mapping.items():
            require(sha(path) == expected, 'Frozen evidence changed: ' + str(path))
            self.hashes[str(path)] = expected

    def metadata(self, folder):
        folder = Path(folder)
        if folder not in self.cached:
            checkpoint = self.load(folder / 'completed.json')
            request = self.load(folder / 'input.json')
            require(checkpoint['request_sha256'] == digest(request), 'Metadata request changed')
            require(checkpoint['engine_digest'] == self.manifest['engine_digest'], 'Metadata engine changed')
            self.check_hashes({folder / k: v for k, v in checkpoint['files_sha256'].items()})
            raw = self.load(folder / 'result.json')
            require(raw['complete'] is True and raw['compile_only'] is True and
                    all(raw[k] is False for k in ('opens_database', 'executes_queries', 'executes_fills')),
                    'Metadata compilation unexpectedly executed a database operation')
            require(sorted(raw['catalog_candidate_ids']) == sorted(c['id'] for c in request['candidates']),
                    'Metadata catalog differs from request')
            self.cached[folder] = (request, {q['id']: q for q in raw['queries']},
                                   self.load(folder / 'semantic-proof.json')['queries'])
        return self.cached[folder]

    def generated_prices(self, source, problem):
        """Independently trace prices to explicit jobs, never rewrite outputs."""
        root, manifest = self.root, self.manifest
        done = self.load(root / 'estimate-complete.json')
        selected = self.load(root / 'selection-complete.json')
        require(manifest['pricing'] == 'generated_explicit_complete_plan_no_implicit_rewrite_search' and
                manifest['estimation_environment'] == {'NEUG_DISABLE_INDEX_REWRITE': '1', 'NEUG_CARDINALITY_ESTIMATOR': 'selection'} and
                manifest['rewrite_costs_used_for_selection'] is False and
                manifest['validation_may_modify_selection_model'] is False and
                done['status'] == selected['status'] == 'passed' and
                done['implicit_rewrite_searches'] == selected['implicit_rewrite_searches'] == 0 and
                selected['rewrite_costs_used_for_selection'] is False,
                'Selection has not remained independent of implicit rewrite search')
        require(problem == self.load(root / 'estimated/problem.json') and
                not problem['model_provenance'].get('production_plan_extensions'),
                'Validation modified the independently priced model')
        enumeration = self.load(source / 'plans/native-enumeration.json')
        prepared = self.load(source / 'plans/prepared.json')
        expected = {'baseline:' + q['id']: q['cypher'] for q in enumeration['input']['queries']}
        expected.update({j['id']: j['cypher'] for j in prepared['jobs']})
        costs = self.load(root / 'estimated/costs.json')
        require(set(costs) == set(expected) and len(costs) == done['priced_jobs'] == manifest['explicit_cost_jobs'],
                'Direct cost job coverage is incomplete')
        seen = set()
        for checkpoint_path in sorted((root / 'estimated/batches').glob('*/completed.json')):
            folder = checkpoint_path.parent
            checkpoint = self.load(checkpoint_path)
            request = self.load(folder / 'input.json')
            require(checkpoint['request_sha256'] == digest(request) and
                    checkpoint['engine_digest'] == manifest['estimator_engine_digest'] and
                    'database_path' not in request and request['schema'] == str(source / 'catalog/schema.yaml') and
                    request['stats_path'] == str(source / 'catalog/statistics.json'),
                    'Direct estimator input or engine differs')
            self.check_hashes({folder / k: v for k, v in checkpoint['files_sha256'].items()})
            raw = self.load(folder / 'result.json')
            require(raw['complete'] is True and raw['executes_queries'] is False and
                    raw['uses_fill_rewriter'] is False and
                    [q['id'] for q in raw['queries']] == [j['id'] for j in request['queries']],
                    'Direct cost preparation is incomplete or used implicit rewriting')
            for job, row in zip(request['queries'], raw['queries']):
                qid = job['id']
                require(qid not in seen and job['cypher'] == expected[qid] and
                        job['execution_plan'] is True and job['wire_columns'] is True and row['ok'] is True,
                        'Direct estimator changed or duplicated a generated query')
                seen.add(qid)
                score, search = row['execution_cost'], row['index_rewrite_search']
                require(search['compared'] is False and search['alternatives'] == 0 and
                        score['supported'] is True and score['model'] == 'execution-work-v2' and
                        score['stage'] == row['logical_plan_stage'] == 'execution_preparation' and
                        score['unit'] == 'estimated_execution_work' and score['work'] == costs[qid]['work'] and
                        row['wire_columns'] == costs[qid]['wire_columns'],
                        'A direct cost is unsupported, different, or based on implicit rewrite search')
        require(seen == set(expected), 'Some generated plans have no audited direct cost')
        proposals = {p['id']: p for p in prepared['pending_plans']}
        for query in problem['queries']:
            require(F(str(query['baseline_cost'])) == costs['baseline:' + query['id']]['work'],
                    'Baseline price was replaced after direct estimation')
            for plan in query['plans']:
                proposal = proposals[plan['id']]
                job_id = proposal['evidence']['components'][0]['job_id']
                require(proposal['query_id'] == query['id'] and plan['requires'] == proposal['requires'] and
                        F(str(plan['cost'])) == costs[job_id]['work'],
                        'A generated plan price or dependency set was replaced')
        return len(seen)

    def run(self):
        root = self.root
        complete = self.load(root / 'measurement-complete.json')
        require(complete['status'] == 'passed' and complete['method_budget_cases'] == 40,
                'Forty completed, cost-aligned measurements are required')
        self.manifest = manifest = self.load(root / 'manifest.json')
        self.check_hashes(manifest['source_sha256'])
        self.check_hashes(manifest['implementation_sha256'])
        self.check_hashes(complete['evidence_sha256'])
        self.check_hashes(self.load(root / 'engine/snapshot.json')['files_sha256'])
        regression = self.load(root / 'validation/tests-final.json')
        require(regression['python_passed'] is True and
                all(row['exit_code'] == 0 for row in regression['cpp']) and
                regression['total_tests'] == regression['python_tests'] +
                sum(row['passed_tests'] for row in regression['cpp']),
                'Frozen-engine regression suite has not passed')
        q3 = self.load(root / 'validation/q3-symmetry-per-query/summary.json')
        complex_queries = self.load(root / 'validation/complex-view-fixtures/summary.json')
        require(q3['status'] == 'passed' and q3['query_cases'] == len(q3['rows']) == 18 and
                all(row['status'] == 'passed' for row in q3['rows']) and
                complex_queries['status'] == 'passed' and
                complex_queries['fixture_catalog_cases'] == len(complex_queries['rows']) == 98 and
                complex_queries['query_cases'] == 106 and
                all(row['passed'] for row in complex_queries['rows']),
                'Independent semantic fixtures are incomplete or failed')
        self.check_hashes({
            root / 'engine/libneug.so': q3['library_sha256'],
            root / 'engine/validation-binaries/index_rewrite_fixture_runner': q3['runner_sha256'],
            root / 'validation/execute_q3_symmetry_per_query.py': q3['script_sha256'],
            root / 'validation/execute_complex_view_fixtures.py': complex_queries['script_sha256']})
        native_folder = root / 'validation/native-count-selected-plans'
        native = self.load(native_folder / 'summary.json')
        self.check_hashes(native['input_sha256'])
        self.check_hashes({Path(__file__).with_name('lsqb_count_semantics.py'): native['implementation_sha256']})
        self.native_proofs = {(r['evidence'], r['query_id']): r for r in native['rows']}
        self.native_proof_folder = native_folder
        source = Path(manifest['source'])
        cfg = self.load(root / 'experiment.json')
        result = self.load(root / 'results.json')
        final = self.load(root / 'final-selection.json')
        problem = self.load(final['common_problem'])
        alignment = self.load(final['alignment'])
        generated_price_jobs = (self.generated_prices(source, problem)
            if manifest.get('pricing') == 'generated_explicit_complete_plan_no_implicit_rewrite_search' else None)
        require(final['status'] == 'passed' and final['all_selected_query_scores_equal_model_costs'] and
                alignment['status'] == 'passed' and not alignment['regressions'], 'Selection is not aligned')
        require(result['configuration'] == cfg and cfg['runs'] == 5 and cfg['warmup'] == 1 and
                manifest['query_latencies_used_for_selection'] is False, 'Measurement/selection protocol changed')
        require(problem['cost_model_version'] == 'execution-work-v2' and not problem['conflicts'] and
                all(F(str(c['build_cost'])) == F(str(c['maintenance_cost'])) == 0 for c in problem['candidates']),
                'Unexpected cost model or fixed-cost/conflict policy')
        enumeration = self.load(source / 'plans/native-enumeration.json')
        builds = self.load(source / 'plans/native-builds.json')
        originals = {q['id']: q for q in enumeration['input']['queries']}
        queries = {q['id']: q for q in problem['queries']}
        require(originals.keys() == queries.keys() == QUERY_IDS, 'Q1-Q9 must all be present')
        sizes = {c['id']: F(str(c['size_bytes'])) for c in problem['candidates']}
        histories = {h: self.load(root / 'histories' / h / 'history-design.json') for h in HISTORIES}
        for name, history in histories.items():
            require(history['distribution'] == name and history['frequency_design_uses_timings'] is False and
                    set(history['counts']) == QUERY_IDS and sum(history['counts'].values()) == 100000 and
                    sha(history['trace_file']) == history['trace_sha256'], 'History provenance is inconsistent')
        rows = result['results']
        expected = {(h, b, m) for h in HISTORIES for b in BUDGETS for m in LABELS}
        require(len(rows) == len(expected) and {(r['history'], r['budget_bytes'], r['method']) for r in rows} == expected,
                'Incomplete or duplicated experiment grid')
        alignments = {(tuple(r['selected']), r['query_id']): r for r in alignment['queries']}
        baseline = self.load(root / 'baseline/validated.json')
        sf1_q3 = self.load(root / 'validation/sf1-q3-independent-oracle/summary.json')
        require(sf1_q3['status'] == 'passed' and sf1_q3['used_for_final_timings'] is False and
                sf1_q3['expected_rows'] == sf1_q3['actual_rows'] and
                baseline['queries']['q3']['signature'] == [1, sf1_q3['baseline_result_sha256'],
                                                          sf1_q3['baseline_schema_sha256']],
                'Final Q3 baseline differs from the independent full-SF1 bag computation')
        self.check_hashes(sf1_q3['evidence_sha256'])
        configurations, optima, certificates = {}, {}, []
        for row in rows:
            h, budget, method = row['history'], row['budget_bytes'], row['method']
            selected = sorted(row['selected'])
            decision_path = Path(row['decision'])
            decision = self.load(decision_path)
            selection = self.load(decision_path.with_name('selection.json'))
            require(selected == sorted(set(selected)) == sorted(selection['selected']) == sorted(decision['selected']) and
                    decision['feasible'] is True and not decision['violations'], 'Invalid deployed selection')
            size = sum((sizes[c] for c in selected), F())
            require(size == F(str(row['storage_bytes'])) == F(str(decision['size_bytes'])) == F(str(selection['size_bytes']))
                    and size <= budget and row['selected_count'] == len(selected), 'Estimated storage differs')
            counts = histories[h]['counts']
            costs = {qid: model_cost(q, selected) for qid, q in queries.items()}
            total_cost = sum(F(counts[qid], 100000) * cost for qid, cost in costs.items())
            gain = sum(F(counts[qid], 100000) * (F(str(q['baseline_cost'])) - costs[qid]) for qid, q in queries.items())
            require(total_cost == F(str(row['complete_plan_cost'])) and
                    gain == F(str(selection['objective'])) == F(str(decision['objective'])), 'Selection arithmetic differs')
            for record in (selection, decision):
                assigned = {q['query']: q for q in record['query_plans']}
                require(assigned.keys() == QUERY_IDS and all(F(str(assigned[q]['cost'])) == costs[q] and
                    F(str(assigned[q]['frequency'])) == F(counts[q], 100000) for q in QUERY_IDS),
                    'Assigned query cost or frequency differs from the finite model')
            if method == 'plan-exact':
                verify_optimum(selection, gain)
                optima[(h, budget)] = total_cost
                certificates.append({'history': h, 'budget_bytes': budget, 'path': str(decision_path.with_name('selection.json'))})
            cid = digest(selected)[:20] if selected else 'no-index'
            folder = root / 'configurations' / cid if selected else root / 'baseline'
            require(cid == row['configuration_id'] and Path(row['configuration_path']) == folder and
                    row['status'] == 'passed' and row['validated_queries'] == 9, 'Invalid result/configuration mapping')
            if cid not in configurations:
                configurations[cid] = self.configuration(cfg, folder, selected, originals, queries,
                                                          builds, baseline, alignments)
            measured = configurations[cid]
            require(measured['storage_bytes'] == row['actual_storage_bytes'] <= budget, 'Actual storage exceeds Budget')
            weighted = sum(counts[q] * measured['queries'][q]['median_ms'] for q in QUERY_IDS) / 1000
            base_total = sum(counts[q] * baseline['queries'][q]['median_ms'] for q in QUERY_IDS) / 1000
            require(equal_number(weighted, row['weighted_total_seconds']) and
                    equal_number(weighted / 100, row['weighted_average_ms']) and
                    equal_number(base_total / weighted, row['speedup']), 'Frequency-weighted arithmetic differs')
            for qid in sorted(QUERY_IDS):
                q = measured['queries'][qid]
                self.query_rows.append({'history': h, 'budget_bytes': budget, 'method': method,
                    'query_id': qid, 'frequency': counts[qid], 'median_ms': q['median_ms'],
                    'weighted_seconds': counts[qid] * q['median_ms'] / 1000,
                    'model_work': str(costs[qid]), 'actual_work': q['work'], 'configuration_id': cid,
                    'used_candidates': '|'.join(q['used_candidates']), 'semantic_status': q['semantic_status'],
                    'search_complete': q['search']['complete'], 'search_failures': q['search']['failures']})
        require(len(certificates) == 10 and all(F(str(r['complete_plan_cost'])) >= optima[(r['history'], r['budget_bytes'])]
                for r in rows), 'A supplied method beats certified OPT under the same model')
        sample_count = sum(v['samples'] for v in configurations.values())
        require(complete['executed_samples'] == sample_count and complete['unique_catalogs'] == len(configurations) and
                complete['validated_query_cases'] == len(self.query_rows) == 360, 'Completion counts differ')
        audit = {'status': 'passed', 'method_budget_cases': 40, 'query_cases': 360,
            'unique_catalogs': len(configurations), 'executed_samples': sample_count,
            'opt_certificates': certificates, 'search_incompleteness': self.search_limits,
            'candidate_count': len(sizes), 'finite_plan_count': sum(len(q['plans']) for q in queries.values()),
            'all_costs_equal': True, 'all_result_signatures_match_baseline': True,
            'all_actual_storage_within_budget': True, 'query_latencies_used_for_selection': False,
            'frozen_regression_tests': regression['total_tests'],
            'independent_semantic_fixture_queries': q3['query_cases'] + complex_queries['query_cases'],
            'generated_plan_price_jobs': generated_price_jobs,
            'pricing_mode': manifest.get('pricing', 'original_query_production_implicit_plan'),
            'universal_semantic_equivalence_of_all_generated_plans': 'not_claimed',
            'signature_scope': 'compare saved typed signatures; complete raw rows are not exported',
            'artifact_sha256': self.hashes, 'auditor_sha256': sha(__file__)}
        return audit, rows, builds, histories

    def configuration(self, cfg, folder, selected, originals, queries, builds, baseline, alignments):
        mf = folder / 'measurements' if selected else folder
        observed = self.load(mf / 'validated.json')
        require(observed['status'] == 'passed' and not observed['failures'] and
                set(observed['queries']) == QUERY_IDS and observed['implicit_rewrite'] is bool(selected),
                'Incomplete or incorrectly configured measurements')
        snapshot = self.load(mf / 'database-snapshot.json')
        targets = {cid: [{'table': b['target'], 'columns': b['value_columns'] +
            ([b['presence_column']] if b.get('presence_column') else [])} for b in builds[cid]['branches']]
            for cid in selected}
        context = digest({'experiment': cfg, 'selected_targets': targets, 'database_snapshot': snapshot,
            'baseline_signatures': {q: r['signature'] for q, r in baseline['queries'].items()} if selected else None})
        storage = 0
        if selected:
            identity = self.load(folder / 'selected.json')
            require(identity == {'selected': selected, 'engine_digest': cfg['engine_digest'],
                    'builds_sha256': digest({c: builds[c] for c in selected})}, 'Materialization identity differs')
            deployment = self.load(folder / 'build-complete.json')
            require(deployment['selected'] == selected and set(deployment['storage']) == set(selected) and
                    deployment['database_snapshot'] == snapshot, 'Deployment coverage or snapshot differs')
            for item in deployment['storage'].values():
                require(item['unit'] == 'bytes' and all(v >= 0 for v in item['file_growth_bytes'].values()) and
                        sum(item['file_growth_bytes'].values()) == item['allocated_file_growth_bytes'] and
                        item['value'] == item['allocated_file_growth_bytes'] + item['metadata_allowance_bytes'],
                        'Physical storage accounting differs')
                storage += item['value']
            require(storage == deployment['storage_bytes'], 'Deployment storage total differs')
        results = {}
        for qid in sorted(QUERY_IDS):
            q = observed['queries'][qid]
            job = self.load(mf / (qid + '-input.json'))
            raw = self.load(mf / (qid + '-output.json'))
            checkpoint = self.load(mf / (qid + '-checkpoint.json'))
            require(job['queries'] == [{'id': qid, 'cypher': originals[qid]['cypher'],
                    'ordered': False, 'capture_logical_plan': True}] and not job['commands'] and
                    job['database'] == str(folder / 'database') and job['runs'] == 5 and job['warmup'] == 1,
                    'Runtime input is not the complete original query')
            from .runtime_statistics_policy import verify_runtime_options
            verify_runtime_options(cfg, job, raw)
            require(checkpoint['key'] == digest([job, cfg['query_timeout_seconds'], context, cfg['engine_digest']], compact=True)
                    and checkpoint['result'] == raw, 'Measurement checkpoint identity differs')
            require(raw['complete'] is True and raw['process_status'] == raw['batch_process_status'] == 0 and
                    len(raw['queries']) == 1, 'Incomplete query execution')
            raw_query = raw['queries'][0]
            require(raw_query['ok'] is True and raw_query['plan_capture_ok'] is True and
                    raw_query['plan_source'] == 'opened_database_catalog' and
                    raw_query['catalog_directory'] == str(folder / 'database') and
                    raw_query['NEUG_DISABLE_INDEX_REWRITE'] == ('0' if selected else '1') and
                    raw_query.get('NEUG_INDEX_REWRITE_ALLOW_TARGETS') is None, 'Actual rewrite environment differs')
            branches = [b for values in targets.values() for b in values]
            def matches(index, branch):
                actual, required = set(index['target_columns']), set(branch['columns'])
                return index['state'] == 'READY' and index['table'] == branch['table'] and required <= actual and all(
                    name.startswith('__neug_fill_state_') for name in actual - required)
            ready = raw_query['ready_fill_indexes']
            require(all(any(matches(i, b) for i in ready) for b in branches) and
                    all(any(matches(i, b) for b in branches) for i in ready), 'READY catalog differs from selected set')
            median = verify_samples(q, raw_query, baseline['queries'][qid])
            cost = raw_query['execution_cost']
            require(cost == q['execution_cost'] and cost['supported'] is True and cost['model'] == 'execution-work-v2' and
                    cost['unit'] == 'estimated_execution_work' and type(cost['work']) is int and
                    cost['stage'] == raw_query['logical_plan_stage'] == 'execution_preparation' and
                    F(cost['work']) == model_cost(queries[qid], selected), 'Actual score differs from metadata model')
            search = raw_query['index_rewrite_search']
            require(search == q['index_rewrite_search'], 'Search diagnostics differ')
            if not search['complete'] or search['failures']:
                self.search_limits.append({'configuration': str(folder), 'query_id': qid, **search})
            evidence = alignments[(tuple(selected), qid)]
            request, metadata, proofs = self.metadata(evidence['evidence'])
            require({c['id'] for c in request['candidates']} == set(selected) and
                    next(v for v in request['queries'] if v['id'] == qid)['cypher'] == originals[qid]['cypher'] and
                    metadata[qid]['execution_cost']['work'] == cost['work'] and
                    F(str(evidence['model_cost'])) == F(str(evidence['production_cost'])) == cost['work'],
                    'Production closure evidence differs from actual execution')
            if qid in {'q1', 'q2', 'q3'}:
                native = self.native_proofs.get((evidence['evidence'], qid))
                require(native is not None and native['status'] == 'bound_semantics_proved',
                        'A selected Q1-Q3 plan lacks its independent bound semantic proof')
                self.check_hashes({Path(evidence['evidence']) / 'result.json': native['result_sha256'],
                    self.native_proof_folder / native['proof']: native['proof_sha256']})
            results[qid] = {'median_ms': median, 'work': cost['work'], 'search': search,
                'used_candidates': q['plan_mentions_selected_candidates'], 'semantic_status': proofs[qid]['status']}
        return {'queries': results, 'storage_bytes': storage, 'samples': 54}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--document', type=Path, required=True)
    args = parser.parse_args(argv)
    auditor = Audit(args.root)
    audit, rows, builds, histories = auditor.run()
    root, document = args.root.resolve(), args.document.resolve()
    (root / 'measurement-audit.json').write_text(json.dumps(audit, indent=2) + '\n')
    with (root / 'query-results.csv').open('w') as output:
        writer = csv.DictWriter(output, fieldnames=list(auditor.query_rows[0]))
        writer.writeheader()
        writer.writerows(auditor.query_rows)
    indexes = root / 'indexes'
    indexes.mkdir(exist_ok=True)
    exports = []
    for row in rows:
        name = f'{row["history"]}-{row["budget_bytes"]}-{row["method"]}.cypher'
        commands = [command for cid in sorted(row['selected']) for command in builds[cid]['commands']]
        body = '// Automatically selected native definitions, in deployment order.\n\n' + '\n\n'.join(commands) + '\n'
        (indexes / name).write_text(body)
        exports.append({k: row[k] for k in ('history', 'budget_bytes', 'method', 'selected', 'actual_storage_bytes')} |
                       {'file': name, 'commands_sha256': digest(commands), 'file_sha256': sha(indexes / name)})
    (indexes / 'index-manifest.json').write_text(json.dumps(exports, indent=2) + '\n')
    lines = ['LSQB SF1 automatic indexes and implicit rewriting', '',
        'Q1–Q9 (including Q5), decimal budgets of 0, 2, 8, 32 and 128 MB, four methods and two histories: 40 configurations. '
        'The production side receives only the original queries and the registered index set. Each query is warmed up once and timed five times; '
        'the median times the request frequency is summed; each history has 100,000 requests, and the 100,000 queries were not replayed concurrently.', '',
        f'The finite model has {audit["candidate_count"]} candidates and {audit["finite_plan_count"]:,} plans. '
        'All 10 OPT runs have an exact objective and an infeasibility certificate for a strictly better objective. The OPT guarantee holds for this finite cost model only; '
        'actual times still depend on cost model error and the runtime environment.', '']
    if audit['generated_plan_price_jobs'] is not None:
        lines += [f'Before selection, {audit["generated_plan_price_jobs"]:,} original/generated query plans were priced independently '
            'with the same frozen statistics and execution-work-v2, with implicit rewrite search off. The four algorithms read only these prices. '
            'The database implicit rewriter checked the final index sets only after selection; the check did not feed back prices, add plans or reselect. '
            'Pricing and actual rewriting use the same cost model; estimated work is not the same as actual milliseconds.', '']
    for history in HISTORIES:
        selected_rows = {(r['budget_bytes'], r['method']): r for r in rows if r['history'] == history}
        lines += [('Uniform history' if history == 'uniform' else 'Hot-spot history (Q4 and Q8 40% each)') + ', weighted total time in seconds:', '',
            '| Budget MB | ' + ' | '.join(LABELS.values()) + ' |', '| ---: | ---: | ---: | ---: | ---: |']
        for budget in BUDGETS:
            lines.append('| ' + str(budget // 1000000) + ' | ' + ' | '.join(
                f'{selected_rows[(budget, method)]["weighted_total_seconds"]:,.3f}' for method in LABELS) + ' |')
        lines += ['', 'Indexes / billed MB:', '',
            '| Budget MB | ' + ' | '.join(LABELS.values()) + ' |', '| ---: | ---: | ---: | ---: | ---: |']
        for budget in BUDGETS:
            lines.append('| ' + str(budget // 1000000) + ' | ' + ' | '.join(
                f'{selected_rows[(budget, method)]["selected_count"]} / '
                f'{selected_rows[(budget, method)]["actual_storage_bytes"] / 1e6:.3f}' for method in LABELS) + ' |')
        lines.append('')
    lines += [f'{audit["unique_catalogs"]} distinct catalogs (including the baseline) and {audit["executed_samples"]:,} samples; '
        'the typed result signatures of all samples match the index-free baseline of the same engine. An independent audit recomputed the medians and frequency-weighted times '
        'and checked the original queries, READY index sets, catalog costs, budgets, frozen files and certificates. '
        'Index space is billed as the per-file positive allocated-block growth plus a 4 KiB reservation per DDL statement.', '',
        'This run also ran independent small-graph checks: Q3 covers parallel edges, repeated place paths, bound filters and the empty graph; '
        'Q5–Q9 cover duplicate rows, OPTIONAL, anti-existence and staged aggregation. '
        'The checks use the original automatically generated index definitions and the original queries; expected values come from an independent Python bag computation. '
        'Small-graph results, regression tests and per-class semantic analysis are recorded below; registering an index does not mean that the actual plan uses it.', '',
        'Q1–Q3 also have independent binding proofs: each actual FILL source is expanded, the multiplicity of every binding and edge is kept, '
        'the original relationships consumed by the uses are checked to be disjoint, and the result is compared with the multigraph of the original query. The proofs for boolean existence indexes '
        'assume the at-most-one-row multiplicity constraints declared in the schema; these constraints also have full-scan records on the current SF1 snapshot. '
        'A binding proof is not a general correctness proof of every physical operator such as joins or Intersect.', '',
        'The current finite COUNT prover does not cover every OPTIONAL, predicate and staged aggregation. '
        'The report keeps the proof status of each plan and does not claim that all generated plans are proven equivalent on arbitrary data. '
        'Execution checks only show that the saved sample results agree on the current SF1 snapshot; result files keep hashes, not full result rows.', '',
        f'In the final catalogs, {len(audit["search_incompleteness"])} queries record a truncated search or an unsupported branch; '
        'cost closure confirmed that these catalogs are no worse than the available plans of the finite model, which does not show that all valid rewrites were exhausted.', '',
        'Identical index sets share the measurements of this run, and the two histories are weighted separately; the times of this run were not used to choose indexes. '
        'The first compilation happens during warm-up, and the separate plan capture is not counted as run time. The five samples were not randomly interleaved, and no confidence intervals were computed.', '',
        'Files to check:', '']
    for label, path in [('Results JSON', root / 'results.json'), ('Results CSV', root / 'results.csv'),
                        ('Per-query CSV (360 rows)', root / 'query-results.csv'),
                        ('Independent audit', root / 'measurement-audit.json'),
                        ('Index statements of the 40 configurations', indexes / 'index-manifest.json'),
                        ('Final selection', root / 'final-selection.json'),
                        ('Independent binding proofs of the final Q1–Q3 catalogs', root / 'validation/native-count-selected-plans/summary.json'),
                        ('Semantic analysis of COUNT, duplicate-row and existence indexes', root / 'validation/native-count-semantic-review.md'),
                        ('Regression tests of the frozen engine', root / 'validation/tests-final.json'),
                        ('Independent Q3 small-graph checks', root / 'validation/q3-symmetry-per-query/summary.json'),
                        ('Independent Q3 count on the full SF1 data', root / 'validation/sf1-q3-independent-oracle/summary.json'),
                        ('Q3 search and Intersect semantic analysis', root / 'validation/q3-search-and-intersect-review.md'),
                        ('Independent Q5–Q9 small-graph checks', root / 'validation/complex-view-fixtures/summary.json'),
                        ('Per-class semantic analysis of Q5–Q9', root / 'validation/complex-query-semantic-review.md')]:
        lines.append('- [' + label + '](' + os.path.relpath(path, document.parent) + ')')
    document.parent.mkdir(parents=True, exist_ok=True)
    document.write_text('\n'.join(lines) + '\n')
    print(json.dumps({k: audit[k] for k in ('status', 'method_budget_cases', 'query_cases', 'executed_samples')}))


if __name__ == '__main__':
    main()
