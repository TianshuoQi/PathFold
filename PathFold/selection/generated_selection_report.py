"""Audit independent selection and fresh runtime evidence for either benchmark.

This reporter never changes a model or runs a query. Estimated-cost differences
are retained as measurements, while invalid selections/results are errors.
"""
import argparse
import csv
from fractions import Fraction as F
import json
import os
from pathlib import Path

from .generated_costs import batch_costs, catalog_fills
from .generated_price_reuse import PriceReuse, storage_prices
from .materialization_provenance import validate_reuse
from .lsqb_implicit_report import (Audit as Evidence, BUDGETS, LABELS,
    digest, equal_number, model_cost, require, sha, verify_optimum, verify_samples)
from .select import save
from .runtime_statistics_policy import verify_runtime_options


class Audit(Evidence):
    def materialization(self, cfg, folder, selected, builds, deployment):
        """Retain and verify the provenance of a reused physical catalog."""
        require(not (folder / 'DO_NOT_REUSE_OR_MEASURE.json').exists(),
                'Materialized catalog is quarantined')
        path = folder / 'reuse.json'
        require(bool(deployment.get('materialization_reused')) == path.is_file(),
                'Materialization reuse evidence is missing or unrecorded')
        if not path.is_file():
            return None
        proof = validate_reuse(folder, selected, digest({cid: builds[cid] for cid in selected}),
                               cfg.get('database'), cfg.get('database_snapshot'), cfg['engine_digest'])
        require(proof['deployment'] == deployment, 'Reused deployment changed during report')
        self.check_hashes(proof['evidence_sha256'])
        return proof['reuse']

    def prices(self, selection_root, source, manifest, problem):
        completed = self.load(selection_root / 'estimate-complete.json')
        selected = self.load(selection_root / 'selection-complete.json')
        require(completed['status'] == selected['status'] == 'passed' and
                completed['implicit_rewrite_searches'] == selected['implicit_rewrite_searches'] == 0 and
                selected['rewrite_costs_used_for_selection'] is False and
                manifest['rewrite_costs_used_for_selection'] is False,
                'Selection used implicit rewrite prices or did not finish')
        prepared = self.load(source / 'plans/prepared.json')
        enumeration = self.load(source / 'plans/native-enumeration.json')
        builds = self.load(source / 'plans/native-builds.json')
        catalog = self.load(source / 'catalog/completed.json')
        candidates = {c['id']: c for c in enumeration['candidates']}
        override = manifest.get('storage_prices')
        if override:
            require(str(Path(override).resolve()) in manifest['source_sha256'],
                    'Space-budget override is not a frozen selection input')
            self.load(override)
        storage = storage_prices(source, override, candidates)
        model_candidates = {c['id']: c for c in problem['candidates']}
        require(len(candidates) == len(enumeration['candidates']) and
                len(model_candidates) == len(problem['candidates']) and
                candidates.keys() == storage.keys() == model_candidates.keys() == builds.keys() and
                catalog['catalog_kind'] == 'hypothetical' and catalog['physical_builds'] == 0 and
                manifest['historical_candidate_space_observations_used'] is False,
                'Independent model candidate universe or fresh storage provenance differs')
        for cid, candidate in model_candidates.items():
            require(storage[cid]['unit'] == 'bytes' and F(str(storage[cid]['value'])) >= 0 and
                    F(str(candidate['size_bytes'])) == F(str(storage[cid]['value'])) and
                    candidate.get('requires', []) == candidates[cid].get('requires', []),
                    'Candidate storage price or dependency set changed')
        fills = catalog_fills(builds)
        expected = {'baseline:' + q['id']: q['cypher'] for q in enumeration['input']['queries']}
        expected.update({j['id']: j['cypher'] for j in prepared['jobs']})
        costs = self.load(selection_root / 'estimated/costs.json')
        require(set(costs) == set(expected) and len(costs) == completed['priced_jobs'],
                'Independent prices do not cover every explicit job')
        reuse_info = manifest.get('independent_price_reuse')
        reuse = (PriceReuse(reuse_info['prior_run'],
                 manifest.get('estimator_engine_digest', manifest['engine_digest']))
                 if reuse_info else None)
        require(not reuse or reuse.provenance == reuse_info,
                'Independent-price reuse provenance changed')
        seen, reused_jobs, preparations = set(), 0, 0
        for path in sorted((selection_root / 'estimated/batches').glob('*/completed.json')):
            checkpoint, folder = self.load(path), path.parent
            request = self.load(folder / 'input.json')
            require(checkpoint['request_sha256'] == digest(request) and
                    checkpoint['engine_digest'] == manifest.get('estimator_engine_digest', manifest['engine_digest']) and
                    request['schema'] == str(source / 'catalog/schema.yaml') and
                    request['stats_path'] == str(source / 'catalog/statistics.json') and
                    request['catalog_fills'] == fills and 'database_path' not in request,
                    'Direct-price engine, source metadata or job changed')
            self.check_hashes({folder / name: value for name, value in checkpoint['files_sha256'].items()})
            raw = self.load(folder / 'result.json')
            batch = batch_costs(request['queries'], raw, fills=fills)
            require(bool(checkpoint.get('independent_prices_reused')) is bool(reuse),
                    'Batch reuse differs from the frozen selection manifest')
            if reuse:
                verified, evidence = reuse.verify_batch(int(folder.name), request)
                require(self.load(folder / 'reuse.json') == evidence and verified == batch and
                        checkpoint.get('metadata_preparations') == 0,
                        'Cached independent prices do not match their original evidence')
                self.check_hashes({folder / name: value for name, value in evidence['files_sha256'].items()})
                reused_jobs += len(batch)
            else:
                require(not (folder / 'reuse.json').exists(), 'Unrecorded reuse evidence')
                require(checkpoint.get('metadata_preparations', len(batch)) == len(batch),
                        'Metadata preparation count differs')
                preparations += len(batch)
            for job in request['queries']:
                qid = job['id']
                require(qid not in seen and expected[qid] == job['cypher'] and
                        costs[qid] == batch[qid], 'Explicit query price was replaced or duplicated')
                seen.add(qid)
        require(seen == set(expected), 'Missing raw direct-price evidence')
        proposals = {p['id']: p for p in prepared['pending_plans']}
        priced_plans = set()
        for query in problem['queries']:
            require(F(str(query['baseline_cost'])) == costs['baseline:' + query['id']]['work'],
                    'Baseline price was replaced')
            for plan in query['plans']:
                proposal = proposals[plan['id']]
                require(len(proposal['evidence']['components']) == 1 and
                        proposal['query_id'] == query['id'] and proposal['requires'] == plan['requires'] and
                        F(str(plan['cost'])) == costs[proposal['evidence']['components'][0]['job_id']]['work'],
                        'A generated full-plan price or requirement set changed')
                priced_plans.add(plan['id'])
        require(priced_plans == set(proposals), 'Selection omitted supplied generated plans')
        require(reused_jobs == completed.get('reused_independent_prices', 0),
                'Reused independent-price count differs')
        require(preparations == completed.get('metadata_preparations', len(seen)),
                'New metadata preparation count differs')
        return dict(jobs=len(seen), plans=len(priced_plans), reused_jobs=reused_jobs,
                    metadata_preparations=preparations,
                    storage_prices=override), enumeration, builds

    def configuration(self, cfg, folder, selected, originals, queries, builds, baseline):
        measurement = folder / 'measurements' if selected else folder
        observed = self.load(measurement / 'validated.json')
        require(observed['status'] == 'passed' and not observed['failures'] and
                observed['queries'].keys() == baseline['queries'].keys() and
                observed['implicit_rewrite'] is bool(selected), 'Incomplete runtime measurements')
        snapshot = self.load(measurement / 'database-snapshot.json')
        targets = {cid: [{'table': b['target'], 'columns': b['value_columns'] +
            ([b['presence_column']] if b.get('presence_column') else [])} for b in builds[cid]['branches']]
            for cid in selected}
        context = digest(dict(experiment=cfg, selected_targets=targets, database_snapshot=snapshot,
            baseline_signatures={q: r['signature'] for q, r in baseline['queries'].items()} if selected else None))
        storage, reused = 0, None
        if selected:
            require(self.load(folder / 'selected.json') == dict(selected=selected, engine_digest=cfg['engine_digest'],
                builds_sha256=digest({cid: builds[cid] for cid in selected})), 'Different catalog was materialized')
            deployment = self.load(folder / 'build-complete.json')
            require(deployment['selected'] == selected and set(deployment['storage']) == set(selected) and
                    deployment['database_snapshot'] == snapshot, 'Deployment coverage/snapshot differs')
            for entry in deployment['storage'].values():
                require(entry['unit'] == 'bytes' and all(v >= 0 for v in entry['file_growth_bytes'].values()) and
                        sum(entry['file_growth_bytes'].values()) == entry['allocated_file_growth_bytes'] and
                        entry['value'] == entry['allocated_file_growth_bytes'] + entry['metadata_allowance_bytes'],
                        'Physical storage accounting differs')
                storage += entry['value']
            require(storage == deployment['storage_bytes'], 'Physical storage total differs')
            reused = self.materialization(cfg, folder, selected, builds, deployment)
        result = {}
        for qid, observation in observed['queries'].items():
            model_qid = observation['model_query_id']
            job = self.load(measurement / (qid + '-input.json'))
            raw = self.load(measurement / (qid + '-output.json'))
            checkpoint = self.load(measurement / (qid + '-checkpoint.json'))
            verify_runtime_options(cfg, job, raw)
            require(job['queries'] == [dict(id=qid, cypher=originals[model_qid]['cypher'],
                ordered=False, capture_logical_plan=True)] and not job['commands'] and
                job['database'] == str(folder / 'database') and job['runs'] == 5 and job['warmup'] == 1,
                'Runtime did not submit the original query with the authorized sampling protocol')
            require(checkpoint['key'] == digest([job, cfg['query_timeout_seconds'], context, cfg['engine_digest']], compact=True)
                    and checkpoint['result'] == raw and raw['complete'] is True and
                    raw['process_status'] == raw['batch_process_status'] == 0 and len(raw['queries']) == 1,
                    'Runtime checkpoint or process evidence differs')
            actual = raw['queries'][0]
            require(actual['ok'] is True and actual['plan_capture_ok'] is True and
                    actual['plan_source'] == 'opened_database_catalog' and
                    actual['catalog_directory'] == str(folder / 'database') and
                    actual['NEUG_DISABLE_INDEX_REWRITE'] == ('0' if selected else '1') and
                    actual.get('NEUG_INDEX_REWRITE_ALLOW_TARGETS') is None,
                    'Actual execution did not use the normal implicit rewrite policy')
            branches = [b for value in targets.values() for b in value]
            def matches(index, branch):
                columns, required = set(index['target_columns']), set(branch['columns'])
                return (index['state'] == 'READY' and index['table'] == branch['table'] and required <= columns and
                        all(name.startswith('__neug_fill_state_') for name in columns - required))
            ready = actual['ready_fill_indexes']
            require(all(any(matches(i, b) for i in ready) for b in branches) and
                    all(any(matches(i, b) for b in branches) for i in ready), 'READY catalog differs from selection')
            median = verify_samples(observation, actual, baseline['queries'][qid])
            score = actual['execution_cost']
            require(score == observation['execution_cost'] and score['supported'] is True and
                    score['model'] == 'execution-work-v2' and score['unit'] == 'estimated_execution_work' and
                    score['stage'] == actual['logical_plan_stage'] == 'execution_preparation' and
                    type(score['work']) is int and score['work'] >= 0, 'Invalid actual-plan cost evidence')
            search = actual['index_rewrite_search']
            require(search == observation['index_rewrite_search'], 'Rewrite search diagnostics differ')
            if not search['complete'] or search['failures']:
                self.search_limits.append(dict(configuration=str(folder), query_id=qid, **search))
            result[qid] = dict(model_query_id=model_qid, median_ms=median, work=score['work'],
                generated_model_work=str(model_cost(queries[model_qid], selected)),
                used_candidates=observation['plan_mentions_selected_candidates'])
        return dict(queries=result, storage_bytes=storage, samples=6 * len(result),
                    materialization_reuse=reused)

    def run(self):
        root = self.root
        manifest = self.load(root / 'manifest.json')
        selection_root = Path(manifest.get('selection_root', root))
        selection_manifest = self.load(selection_root / 'manifest.json')
        source = Path(selection_manifest['source'])
        for mf in (manifest, selection_manifest):
            for key in ('source_sha256', 'implementation_sha256'):
                self.check_hashes(mf[key])
        snapshots = {Path(path) for mf in (manifest, selection_manifest)
                     for path in mf['source_sha256'] if Path(path).name == 'snapshot.json'}
        require(bool(snapshots), 'Frozen engine snapshot evidence is missing')
        for path in snapshots:
            snapshot = self.load(path)
            require(bool(snapshot.get('files_sha256')), 'Frozen engine binary hashes are missing')
            self.check_hashes({path.parent / name: value
                               for name, value in snapshot['files_sha256'].items()})
        complete = self.load(root / 'measurement-complete.json')
        require(complete['status'] == 'passed_correct_query_measurements' and
                complete['runtime_costs_used_to_reselect'] is False and
                complete['historical_timing_samples_reused'] is False,
                'Fresh independent-selection measurements are incomplete')
        self.check_hashes(complete['evidence_sha256'])
        problem = self.load(selection_root / 'estimated/problem.json')
        require(problem['execution_policy']['implicit_rewrite_is_validation_only'] is True and
                not problem['model_provenance'].get('production_plan_extensions'), 'Selection model includes rewrite feedback')
        pricing, enumeration, builds = self.prices(selection_root, source, selection_manifest, problem)
        cfg = self.load(root / 'experiment.json')
        result = self.load(root / 'results.json')
        require(result['configuration'] == cfg and cfg['runs'] == 5 and cfg['warmup'] == 1,
                'Saved results use a different experiment configuration')
        originals = {q['id']: q for q in enumeration['input']['queries']}
        queries = {q['id']: q for q in problem['queries']}
        require(queries.keys() == originals.keys(), 'Original workload coverage differs')
        baseline = self.load(root / 'baseline/validated.json')
        if 'histories' in result:
            histories = result['histories']
            for name, history in histories.items():
                require(history == self.load(root / 'histories' / name / 'history-design.json') and
                        history['frequency_design_uses_timings'] is False and
                        sha(history['trace_file']) == history['trace_sha256'], 'History provenance differs')
        else:
            workload = self.load(root / 'workload.json')
            histories = {'authorized': {'counts': {q['model_query_id']: q['count'] for q in workload}}}
        require(all(set(h['counts']) == set(queries) and sum(h['counts'].values()) == 100000
                    for h in histories.values()), 'Unexpected workload frequencies')
        rows = result['results']
        expected = {(h, b, m) for h in histories for b in BUDGETS for m in LABELS}
        require(len(rows) == len(expected) and
                {(r.get('history', 'authorized'), r['budget_bytes'], r['method']) for r in rows} == expected,
                'Missing or duplicate method/budget/history case')
        sizes = {c['id']: F(str(c['size_bytes'])) for c in problem['candidates']}
        configurations, certificates, by_case = {}, [], {}
        for row in rows:
            h, budget, method = row.get('history', 'authorized'), row['budget_bytes'], row['method']
            selected = sorted(row['selected'])
            decision_path = Path(row['decision'])
            decision, selection = self.load(decision_path), self.load(decision_path.with_name('selection.json'))
            require(selected == sorted(set(selected)) == sorted(decision['selected']) == sorted(selection['selected']) and
                    decision['feasible'] is True and not decision['violations'], 'Invalid selected deployment')
            size = sum((sizes[c] for c in selected), F())
            require(size == F(str(row['storage_bytes'])) == F(str(decision['size_bytes'])) == F(str(selection['size_bytes']))
                    and size <= budget and row['selected_count'] == len(selected), 'Estimated storage differs')
            counts = histories[h]['counts']
            costs = {qid: model_cost(q, selected) for qid, q in queries.items()}
            total = sum(F(counts[qid], 100000) * cost for qid, cost in costs.items())
            gain = sum(F(counts[qid], 100000) * (F(str(q['baseline_cost'])) - costs[qid]) for qid, q in queries.items())
            require(total == F(str(row['complete_plan_cost'])) and
                    gain == F(str(decision['objective'])) == F(str(selection['objective'])), 'Finite-model arithmetic differs')
            for document in (selection, decision):
                assigned = {q['query']: q for q in document['query_plans']}
                require(assigned.keys() == queries.keys() and all(F(str(assigned[q]['cost'])) == costs[q] and
                    F(str(assigned[q]['frequency'])) == F(counts[q], 100000) for q in queries), 'Assigned query prices differ')
            if method == 'plan-exact':
                verify_optimum(selection, gain)
                certificates.append(str(decision_path.with_name('selection.json')))
            cid = digest(selected)[:20] if selected else 'no-index'
            folder = root / 'configurations' / cid if selected else root / 'baseline'
            require(row['configuration_id'] == cid and Path(row['configuration_path']) == folder and
                    row['status'] == 'passed' and row['validated_queries'] == len(queries), 'Runtime catalog mapping differs')
            if cid not in configurations:
                configurations[cid] = self.configuration(cfg, folder, selected, originals, queries, builds, baseline)
            measured = configurations[cid]
            require(measured['storage_bytes'] == row['actual_storage_bytes'] <= budget, 'Actual storage exceeds budget')
            seconds = sum(counts[q['model_query_id']] * q['median_ms'] for q in measured['queries'].values()) / 1000
            base_seconds = sum(counts[q['model_query_id']] * q['median_ms'] for q in baseline['queries'].values()) / 1000
            require(equal_number(seconds, row['weighted_total_seconds']) and
                    equal_number(seconds / 100, row['weighted_average_ms']) and
                    equal_number(base_seconds / seconds, row['speedup']), 'Frequency-weighted runtime arithmetic differs')
            by_case[h, budget, method] = row
            for qid, q in measured['queries'].items():
                self.query_rows.append(dict(history=h, budget_bytes=budget, method=method, query_id=qid,
                    **q, frequency=counts[q['model_query_id']], configuration_id=cid))
        for h in histories:
            for budget in BUDGETS:
                c = {m: F(str(by_case[h, budget, m]['complete_plan_cost'])) for m in LABELS}
                require(c['plan-exact'] <= c['plan-approx'] <= min(c['frequency-first'], c['single-gain-density']),
                        'Same-model OPT or approximation/baseline bound is violated')
        samples = sum(c['samples'] for c in configurations.values())
        require(complete['method_budget_cases'] == len(rows) and complete['unique_catalogs'] == len(configurations) and
                complete['validated_query_cases'] == len(self.query_rows) and complete['executed_samples'] == samples and
                len(certificates) == 5 * len(histories), 'Completion counts differ')
        differences = [dict(configuration=cid, query_id=qid, **q) for cid, c in configurations.items()
            for qid, q in c['queries'].items() if F(q['generated_model_work']) != q['work']]
        audit = dict(status='passed_evidence_audit', method_budget_cases=len(rows), query_cases=len(self.query_rows),
            unique_catalogs=len(configurations), executed_samples=samples, opt_certificates=certificates,
            candidate_count=len(sizes), independent_pricing=pricing, generated_model_runtime_cost_differences=differences,
            search_incompleteness=self.search_limits, all_results_equal_baseline=True, all_actual_storage_within_budget=True,
            runtime_costs_used_for_selection=False, all_model_rankings_satisfied=True,
            universal_semantic_equivalence_of_all_generated_plans='not_claimed', artifact_sha256=self.hashes,
            auditor_sha256=sha(__file__))
        return audit, rows, builds, histories


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--document', type=Path, required=True)
    args = parser.parse_args(argv)
    auditor = Audit(args.root)
    audit, rows, builds, histories = auditor.run()
    root, document = args.root.resolve(), args.document.resolve()
    save(root / 'measurement-audit.json', audit)
    with (root / 'query-results.csv').open('w') as stream:
        writer = csv.DictWriter(stream, fieldnames=list(auditor.query_rows[0]))
        writer.writeheader()
        writer.writerows(auditor.query_rows)
    exports, indexes = [], root / 'indexes'
    indexes.mkdir(exist_ok=True)
    for row in rows:
        name = f'{row.get("history", "authorized")}-{row["budget_bytes"]}-{row["method"]}.cypher'
        commands = [command for cid in sorted(row['selected']) for command in builds[cid]['commands']]
        (indexes / name).write_text('\n\n'.join(commands) + '\n')
        exports.append(dict(history=row.get('history', 'authorized'), budget_bytes=row['budget_bytes'],
            method=row['method'], selected=row['selected'], path=str(indexes / name), sha256=sha(indexes / name)))
    save(indexes / 'index-manifest.json', exports)
    lines = ['Independent generation, pricing and selection, with implicit-rewrite validation of the original queries', '',
        f'{audit["candidate_count"]} candidates and {audit["independent_pricing"]["plans"]:,} generated plans. '
        'Selection prices the original queries and the generated complete queries independently, with implicit rewriting off and without running queries or materializing indexes. '
        'Implicit rewriting and database execution are validated only after selection, without feeding back prices or reselecting by measured time.', '',
        'Each original query is warmed up once and timed five times; the median times the frequency is summed into the simulated time of 100,000 requests. '
        'Identical index sets share the measurements of this run. Budgets are in decimal MB.', '',
        'Prices are in units of execution work, not milliseconds. Measured timing wraps the database Query request '
        'and excludes offline index construction, the separate diagnostic plan capture and result hashing. The warm-up of a read-only query fills the plan cache, '
        'and the five formal samples reuse the cached plan, including cache lookup and execution; the separately recorded diagnostic_prepare_ms '
        'must not be added to each request, nor can the first implicit search cost explain time inversions after cache hits. '
        'Preparation diagnostics and search records are not used to feed back selection prices.', '']
    if audit['independent_pricing']['reused_jobs']:
        lines += [f'This run reused {audit["independent_pricing"]["reused_jobs"]:,} independent pricing results. '
            'Each batch was checked to have the same explicit original queries, FILL metadata, statistics, engine and pricing implementation, '
            'and prices were reverified from the original metadata output; reused objects contain no implicit rewrite prices or execution times. '
            'Space budgets use a separately frozen new estimate file; the point estimates of query row counts are unchanged.', '']
    for h in histories:
        current = {(r['budget_bytes'], r['method']): r for r in rows if r.get('history', 'authorized') == h}
        lines += [h + ': weighted total time (s)', '', '| Budget MB | OPT | Approximation | Frequency-first | Single-gain / space density |',
                  '| ---: | ---: | ---: | ---: | ---: |']
        for budget in BUDGETS:
            lines.append('| ' + str(budget // 1000000) + ' | ' + ' | '.join(
                f'{current[budget, m]["weighted_total_seconds"]:,.3f}' for m in
                ('plan-exact', 'plan-approx', 'frequency-first', 'single-gain-density')) + ' |')
        lines.append('')
    lines += [f'{audit["unique_catalogs"]} actual catalogs and {audit["executed_samples"]:,} samples have typed results identical to the baseline, '
        f'and all actual space is within budget. All {len(audit["opt_certificates"])} OPT runs have exact optimality certificates of the finite model; '
        'the in-model approximation is no worse than the two baselines. Actual time rankings must be read from the table; model certificates do not guarantee a ranking in milliseconds.', '',
        f'The estimated work of generated plans differs from the work of the actually selected plans in {len(audit["generated_model_runtime_cost_differences"])} records, '
        f'and {len(audit["search_incompleteness"])} more records report a truncated search or an unsupported branch; see the audit. '
        'Cost differences are not treated as semantic proofs or overwritten as equal; the scope of the semantic proofs is in the development validation records.', '', 'Files to check:', '']
    for label, path in [('Results', root / 'results.json'), ('Per-query results', root / 'query-results.csv'),
                        ('Raw evidence audit', root / 'measurement-audit.json'), ('Index statements', indexes / 'index-manifest.json')]:
        lines.append(f'- [{label}]({os.path.relpath(path, document.parent)})')
    document.parent.mkdir(parents=True, exist_ok=True)
    document.write_text('\n'.join(lines) + '\n')
    print(json.dumps({key: audit[key] for key in ('status', 'method_budget_cases', 'query_cases', 'executed_samples')}))


if __name__ == '__main__':
    main()
