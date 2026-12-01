"""LSQB selection using original queries, registered views and production costs.

Metadata pricing and selection never use query latency. Both histories share
the same finite alternatives and prices. Only measurements of the identical
physical catalog, queries, engine and timing protocol may be shared.
"""
import argparse
import copy
import csv
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from fractions import Fraction
import json
import os
from pathlib import Path
import subprocess

import yaml

from . import hetionet_implicit_campaign as campaign
from .check_automatic_rewrites import candidate_catalog
from .count_graph_semantics import build_count_catalog
from .estimate import priced_problem
from .hetionet_cost_choice_experiment import (
    Experiment as CatalogBatcher, model_cost, runtime_cost_audit, validate_catalog_score)
from .hetionet_rewrite_rerun import clone_checked
from .production_catalog_cost import schedule
from .select import METHODS, digest, save, solve_budgets
from .synthetic_history import write_history
from .verify_bound_count_semantics import Unproved, Verifier, verify_query
from myscripts.measure_index_runtime import EngineGuard


VERSION = 'lsqb-original-query-production-cost-v1'
BUDGETS = [0, 2000000, 8000000, 32000000, 128000000]
HISTORIES = ('uniform', 'hotspot')


def read(path):
    return json.loads(Path(path).read_text())


def reweight(problem, counts):
    if set(counts) != {q['id'] for q in problem['queries']} or sum(counts.values()) != 100000:
        raise ValueError('History must cover the complete workload with 100,000 requests')
    result = copy.deepcopy(problem)
    for query in result['queries']:
        if type(counts[query['id']]) is not int or counts[query['id']] <= 0:
            raise ValueError('Every original query needs a positive integer frequency')
        query['frequency'] = str(Fraction(counts[query['id']], 100000))
    result['plan_fingerprint'] = digest(result['queries'])
    return result


def weighted_seconds(measured, counts):
    if set(measured['queries']) != set(counts):
        raise ValueError('Cannot weight an incomplete query measurement')
    return sum(counts[qid] * row['median_ms'] for qid, row in measured['queries'].items()) / 1000


def semantic_evidence(row, verifier):
    """Keep proof incompleteness explicit; execution remains a separate gate."""
    trace, baseline = row.get('bound_rewrite_trace', {}), row.get('baseline_bound_rewrite_trace', {})
    if any(t.get('version') != 1 or t.get('capture_error') or not t.get('before') for t in (trace, baseline)):
        raise ValueError('Missing complete original/baseline bound trace')
    if trace['before'] != baseline['before']:
        raise ValueError('Production binder input differs from the independent original query')
    if not row.get('planned') or not row.get('output_contract_preserved'):
        raise ValueError('Production preparation or output contract failed')
    if not row.get('candidate_ids') and trace['before'] == trace.get('after') and not trace.get('steps'):
        return {'status': 'unchanged_bound_original', 'steps': [], 'executes_queries': False}
    try:
        return verify_query(row, verifier)
    except Unproved as error:
        # The COUNT checker deliberately rejects OPTIONAL, predicates, grouped
        # pipelines and unrecognized logical operators. This is NOT a proof.
        return {'status': 'not_proved_by_finite_count_checker', 'reason': str(error),
            'steps': [{'kind': s.get('kind'), 'index': s.get('index', {}).get('name')}
                      for s in trace.get('steps', [])], 'executes_queries': False,
            'selected_catalog_requirement': 'typed_result_matches_fresh_no_index_baseline'}


def reconcile(problem, actual):
    result, rows, additions, regressions = copy.deepcopy(problem), [], [], []
    queries = {q['id']: q for q in result['queries']}
    for (selected, qid), observed in sorted(actual.items()):
        query = queries[qid]
        expected, cost = model_cost(query, selected), Fraction(str(observed['cost']))
        row = {'selected': list(selected), 'query_id': qid, 'model_cost': str(expected),
            'production_cost': str(cost), 'evidence': observed['evidence']}
        if Fraction(str(observed['baseline_cost'])) != Fraction(str(query['baseline_cost'])):
            row['status'] = 'baseline_changed'
            regressions.append(row)
        elif cost > expected:
            row['status'] = 'production_search_missed_cheaper_available_plan'
            regressions.append(row)
        elif cost < expected:
            required = tuple(observed.get('proved_requires', selected))
            if not set(required) <= set(selected):
                raise ValueError('Production witness requirements exceed selected catalog')
            row['status'] = 'new_cheaper_production_plan'
            plan = {'id': 'production-catalog-' + digest([qid, required])[:24],
                'requires': list(required), 'explicit_views': observed['used_candidates'],
                'cost': observed['cost'], 'cost_scope': 'whole_query',
                'read_use_count': observed['rewrite_steps'],
                'production_cost_evidence': observed['evidence'],
                'requires_evidence': observed.get('requires_evidence'),
                'semantic_check': observed['semantic_status']}
            existing = next((p for p in query['plans'] if p['id'] == plan['id']), None)
            if existing is None:
                query['plans'].append(plan)
                additions.append({'query_id': qid, **plan})
            elif existing['cost'] != plan['cost'] or existing['requires'] != plan['requires']:
                raise ValueError('Frozen catalog acquired conflicting prices')
        else:
            row['status'] = 'aligned'
        rows.append(row)
    result['plan_fingerprint'] = digest(result['queries'])
    result['cost_coverage']['priced_plan_count'] = sum(len(q['plans']) for q in result['queries'])
    result['model_provenance'].setdefault('production_plan_extensions', []).extend(additions)
    return result, {'status': 'failed' if regressions else 'extended' if additions else 'passed',
        'queries': rows, 'additions': additions, 'regressions': regressions,
        'checked_query_catalogs': len(rows), 'runtime_measurements_used_for_selection': False}


class Experiment(CatalogBatcher):
    def __init__(self, args):
        self.args, self.root, self.source = args, args.root.resolve(), args.source.resolve()
        self.library = self.root / 'engine'
        self.probe = self.library / 'check_index_rewrites'
        os.environ['LD_LIBRARY_PATH'] = str(self.library)
        self.env = {**os.environ, 'NEUG_DISABLE_INDEX_REWRITE': '0'}
        self.env.pop('NEUG_INDEX_REWRITE_ALLOW_TARGETS', None)
        self.guard = EngineGuard(self.probe)
        if self.library / 'libneug.so' not in self.guard.paths:
            raise ValueError('Production compiler must load the frozen experiment library')
        self.schema, self.statistics = self.source / 'catalog/schema.yaml', self.source / 'catalog/statistics.json'
        self.enumeration = read(self.source / 'plans/native-enumeration.json')
        self.prepared = read(self.source / 'plans/prepared.json')
        self.builds = read(self.source / 'plans/native-builds.json')
        self.queries, self.contexts, self.groups = schedule(self.enumeration, self.prepared)
        if set(self.queries) != {'q' + str(i) for i in range(1, 10)}:
            raise ValueError('LSQB experiment requires all Q1-Q9 including Q5')
        if read(self.statistics).get('degree_statistics', {}).get('version') != 1:
            raise ValueError('Fresh typed endpoint degree synopsis required')
        base_schema = yaml.safe_load((self.source / 'prepare/schema.yaml').read_text())
        self.verifier = Verifier(build_count_catalog(self.enumeration, self.builds), base_schema)
        self.definitions = {}
        for candidate in self.enumeration['candidates']:
            cid = candidate['id']
            _, definition = candidate_catalog(base_schema, candidate, self.builds[cid])
            self.definitions[cid] = {**definition, 'id': cid}
        self.histories = {}
        for name in HISTORIES:
            folder = self.root / 'histories' / name
            folder.mkdir(parents=True, exist_ok=True)
            design = folder / 'history-design.json'
            if not design.exists():
                write_history(folder, list(self.queries.values()), distribution=name, total=100000, seed=20261103)
            self.histories[name] = read(design)
        files = [self.source / p for p in ('plans/native-enumeration.json', 'plans/native-builds.json',
            'plans/prepared.json', 'prepare/schema.yaml', 'prepare/statistics.json',
            'catalog/schema.yaml', 'catalog/statistics.json', 'catalog/completed.json',
            'experiment.json', 'plans/budget-admission.json', 'prepare/sources.json',
            'enumeration/budget/storage-estimates.json')]
        files += [self.root / 'storage-prior.json', self.root / 'engine/snapshot.json']
        files += [self.root / 'histories' / h / p for h in HISTORIES
                  for p in ('history-design.json', 'history-trace.jsonl')]
        code = [Path(__file__)] + [Path(__file__).with_name(p + '.py') for p in
            ('hetionet_cost_choice_experiment', 'hetionet_implicit_campaign', 'select', 'exact',
             'optimizer', 'ranked_baselines', 'estimate', 'synthetic_history', 'count_graph_semantics',
             'verify_bound_count_semantics', 'check_automatic_rewrites', 'indexed', 'indexed_workload')]
        code += [Path(__file__).resolve().parents[1] / 'myscripts' / (p + '.py') for p in
                 ('index_execution_work_model', 'measure_index_runtime', 'index_runtime_batches')]
        manifest = {'version': VERSION, 'source': str(self.source), 'engine_digest': self.guard.digest,
            'budgets_bytes': BUDGETS, 'methods': list(METHODS.values()), 'histories': list(HISTORIES),
            'metadata_timeout_seconds': args.timeout, 'exact_timeout_seconds': args.exact_timeout,
            'maximum_closure_rounds': args.max_rounds,
            'compiler_environment': {k: v for k, v in self.env.items() if k.startswith('NEUG_')},
            'source_sha256': {str(p): campaign.file_hash(p) for p in files},
            'implementation_sha256': {str(p): campaign.file_hash(p) for p in code},
            'input_to_production': 'original_queries_and_registered_index_catalog_only',
            'query_latencies_used_for_selection': False,
            'semantic_policy': 'scope_limited_COUNT_proofs_plus_execution_validation_of_all_selected_catalogs'}
        campaign.immutable(self.root / 'manifest.json', manifest)
        self.manifest = manifest

    def catalogs(self, groups, phase):
        result = {}
        pool = ThreadPoolExecutor(max_workers=self.args.workers)
        futures = {pool.submit(self.catalog, ids, qids, phase): ids for ids, qids in groups.items()}
        try:
            for done, future in enumerate(as_completed(futures), 1):
                selected, observed = future.result()
                result.update({(selected, qid): row for qid, row in observed.items()})
                if done <= 3 or done % 25 == 0 or done == len(groups):
                    campaign.event('production_cost_catalogs', phase=phase, completed=done, total=len(groups))
        except Exception as error:
            # Cancel queued work immediately. The bounded running subprocesses
            # retain their own timeouts and checkpoints for a reviewed resume.
            pool.shutdown(wait=False, cancel_futures=True)
            save(self.root / phase / 'failure.json', {'status': 'failed', 'error': str(error),
                'completed_query_catalogs': len(result), 'remaining_queued_work_cancelled': True})
            raise
        else:
            pool.shutdown(wait=True)
        self.verify_inputs()
        return result

    def catalog(self, selected, query_ids, phase):
        selected, query_ids = tuple(sorted(set(selected))), sorted(set(query_ids))
        folder = self.root / phase / 'catalogs' / digest([selected, query_ids])[:24]
        request = {'stats_path': str(self.statistics), 'candidates': [self.definitions[c] for c in selected],
            'queries': [{k: self.queries[q][k] for k in ('id', 'cypher', 'parameter_types') if k in self.queries[q]}
                        for q in query_ids]}
        campaign.immutable(folder / 'input.json', request)
        output, checkpoint = folder / 'result.json', folder / 'completed.json'
        if checkpoint.exists():
            saved = read(checkpoint)
            if (saved['request_sha256'] != digest(request) or saved['engine_digest'] != self.guard.digest
                    or any(campaign.file_hash(folder / name) != expected for name, expected in saved['files_sha256'].items())):
                raise ValueError('Production cost checkpoint changed: ' + str(folder))
            return selected, read(folder / 'verification.json')['queries']
        output.unlink(missing_ok=True)
        with (folder / 'probe.log').open('w') as log:
            subprocess.run([str(self.probe), '--compile-only', '--schema', str(self.schema),
                '--input', str(folder / 'input.json'), '--output', str(output)],
                env=self.env, stdout=log, stderr=subprocess.STDOUT, check=True, timeout=self.args.timeout)
        raw = read(output)
        if (raw.get('complete') is not True or raw.get('compile_only') is not True
                or any(raw.get(k) is not False for k in ('opens_database', 'executes_queries', 'executes_fills'))
                or sorted(raw.get('catalog_candidate_ids', [])) != list(selected)
                or sorted(q['id'] for q in raw.get('queries', [])) != query_ids):
            raise ValueError('Incomplete production cost catalog: ' + str(folder))
        observed, proofs = {}, {}
        for row in raw['queries']:
            proof = semantic_evidence(row, self.verifier)
            cost, baseline_cost = validate_catalog_score(row)
            if not set(row.get('candidate_ids', [])) <= set(selected):
                raise ValueError('Production plan reads an unregistered view')
            proofs[row['id']] = proof
            observed[row['id']] = {'cost': cost, 'baseline_cost': baseline_cost,
                'used_candidates': row.get('candidate_ids', []), 'rewrite_steps': len(proof['steps']),
                'evidence': str(folder), 'semantic_status': proof['status'],
                'index_rewrite_search': row.get('index_rewrite_search')}
        save(folder / 'semantic-proof.json', {'queries': proofs})
        save(folder / 'verification.json', {'queries': observed})
        save(checkpoint, {'request_sha256': digest(request), 'engine_digest': self.guard.digest,
            'files_sha256': {p: campaign.file_hash(folder / p) for p in
                ('result.json', 'verification.json', 'semantic-proof.json')}})
        return selected, observed

    def reprice(self):
        prices = self.catalogs(self.groups, 'pricing')
        baseline = {qid: prices[((), qid)]['cost'] for qid in self.queries}
        if any(row['baseline_cost'] != baseline[qid] for (_, qid), row in prices.items()):
            raise ValueError('Original plan cost depends on the registered catalog')
        storage = read(self.source / 'catalog/completed.json')['storage']
        costs = {jid: {'work': prices[context]['cost'], 'cost_unit': 'estimated_execution_work'}
                 for jid, context in self.contexts.items()}
        problem = priced_problem(self.enumeration, self.prepared, storage, costs, provenance={
            'version': VERSION, 'pricing': 'original_query_production_implicit_plan',
            'runtime_measurements_used_for_selection': False, 'manifest_sha256': campaign.file_hash(self.root / 'manifest.json')})
        problem['cost_model_version'] = 'execution-work-v2'
        problem['execution_policy']['runtime_input'] = 'original_query_and_registered_index_set_only'
        for query in problem['queries']:
            for plan in query['plans']:
                row = prices[(tuple(sorted(plan['requires'])), query['id'])]
                plan['production_cost_evidence'] = row['evidence']
                plan['semantic_check'] = row['semantic_status']
        campaign.immutable(self.root / 'estimated/problem.json', problem)
        save(self.root / 'reprice-complete.json', {'status': 'passed', 'catalog_count': len(self.groups),
            'query_catalog_count': len(prices), 'priced_plan_count': len(self.prepared['pending_plans']),
            'semantic_status_counts': dict(Counter(row['semantic_status'] for row in prices.values())),
            'query_latencies_used': False, 'physical_builds': 0})

    def select(self):
        problem = read(self.root / 'estimated/problem.json')
        for iteration in range(self.args.max_rounds):
            folder = self.root / 'selection-rounds' / str(iteration)
            campaign.immutable(folder / 'common-problem.json', problem)
            sets, summary = {}, []
            for history in HISTORIES:
                current = reweight(problem, self.histories[history]['counts'])
                campaign.immutable(folder / history / 'problem.json', current)
                rows = solve_budgets(current, BUDGETS, folder / history / 'selections', methods=tuple(METHODS),
                    enumeration=self.enumeration, universe_mapping='exact', workers=1, time_limit=self.args.exact_timeout)
                if len(rows) != 20 or any(row['selection_status'] != 'completed' for row in rows):
                    raise ValueError('Every method/budget needs a completed decision and OPT certificate')
                for row in rows:
                    decision_path = folder / history / 'selections' / str(row['budget_bytes']) / row['method'] / 'deployment-selection.json'
                    selected = tuple(sorted(read(decision_path)['selected']))
                    sets[selected] = set(self.queries)
                    summary.append({**row, 'history': history, 'selected': list(selected), 'decision': str(decision_path)})
            actual = self.catalogs(sets, 'selected-plans')
            queries = {q['id']: q for q in problem['queries']}
            witness_groups = defaultdict(set)
            for (selected, qid), row in actual.items():
                used = tuple(sorted(row['used_candidates']))
                if row['cost'] < model_cost(queries[qid], selected) and used != selected:
                    witness_groups[used].add(qid)
            witnesses = self.catalogs(witness_groups, 'required-witnesses') if witness_groups else {}
            for (selected, qid), row in actual.items():
                used = tuple(sorted(row['used_candidates']))
                witness = witnesses.get((used, qid))
                if used == selected or witness and witness['cost'] == row['cost']:
                    row.update(proved_requires=list(used), requires_evidence=(witness or row)['evidence'])
            updated, audit = reconcile(problem, actual)
            save(folder / 'production-alignment.json', audit)
            save(folder / 'summary.json', summary)
            if audit['regressions']:
                raise ValueError('Production/model alignment failed: ' + str(folder / 'production-alignment.json'))
            if audit['status'] == 'passed':
                campaign.immutable(self.root / 'final-selection.json', {'status': 'passed', 'round': iteration,
                    'common_problem': str(folder / 'common-problem.json'), 'summary': str(folder / 'summary.json'),
                    'method_budget_cases': 40, 'all_selected_query_scores_equal_model_costs': True,
                    'unique_catalogs': len(sets), 'alignment': str(folder / 'production-alignment.json')})
                return
            problem = updated
        raise ValueError('Production cost closure did not stabilize; measurement is blocked')

    def measure(self):
        final = read(self.root / 'final-selection.json')
        if final['status'] != 'passed' or not final['all_selected_query_scores_equal_model_costs']:
            raise ValueError('Complete production/model alignment required before measurements')
        runner = self.library / 'benchmark_index_queries'
        guard = EngineGuard(runner)
        source_cfg = read(self.source / 'experiment.json')
        cfg = {**source_cfg, 'runner': str(runner), 'engine_digest': guard.digest, 'methods': list(METHODS.values()),
            'histories': list(HISTORIES), 'manual_reference': None,
            # Actual-catalog plan capture and the first uncached request both
            # prepare the original query. Give every method the same deadline.
            'query_timeout_seconds': max(source_cfg['timeout'], 2 * self.args.timeout),
            'build_timeout_seconds': source_cfg['build_timeout'],
            'measurement_policy': 'fresh_original_queries_then_frequency_weighting',
            'cost_model_version': 'execution-work-v2', 'manifest_sha256': campaign.file_hash(self.root / 'manifest.json')}
        campaign.immutable(self.root / 'experiment.json', cfg)
        base = self.root / 'baseline/database'
        source_database = Path(source_cfg['database'])
        clone_checked(source_database, base, source_cfg['database_snapshot'])
        queries = [{**q, 'model_query_id': qid, 'count': self.histories['uniform']['counts'][qid]}
                   for qid, q in sorted(self.queries.items())]
        baseline = campaign.measure(cfg, base, self.root / 'baseline', queries, guard, {})
        problem = read(final['common_problem'])
        audits = {'no-index': runtime_cost_audit(problem, [], baseline)}
        rows, measured = [], {}
        summary = read(final['summary'])
        # Ascending budgets make shared materializations obey the strictest
        # budget at which the same catalog was selected, across both histories.
        summary.sort(key=lambda row: (row['budget_bytes'], row['history'], row['method']))
        for item in summary:
            selected, budget = item['selected'], item['budget_bytes']
            cid = digest(selected)[:20] if selected else 'no-index'
            if selected and cid not in measured:
                campaign.event('materialize_and_measure', configuration=cid, budget_bytes=budget, indexes=len(selected))
                folder = self.root / 'configurations' / cid
                database, deployment = campaign.deploy(cfg, base, self.builds, selected, folder, budget, guard)
                result = campaign.measure(cfg, database, folder / 'measurements', queries, guard,
                    campaign.targets(self.builds, selected), baseline=baseline)
                measured[cid] = result, deployment
                audits[cid] = runtime_cost_audit(problem, selected, result)
            result, deployment = measured[cid] if selected else (baseline, {'storage_bytes': 0, 'build_wall_seconds': 0})
            if deployment['storage_bytes'] > budget:
                raise ValueError('Actual storage exceeds Budget; preserve evidence and reprice storage for all methods')
            history = item['history']
            total = weighted_seconds(result, self.histories[history]['counts'])
            rows.append({**item, 'status': 'passed', 'configuration_id': cid,
                'configuration_path': str(self.root / 'configurations' / cid if selected else self.root / 'baseline'),
                'actual_storage_bytes': deployment['storage_bytes'], 'weighted_total_seconds': total,
                'weighted_average_ms': total / 100, 'speedup': weighted_seconds(baseline, self.histories[history]['counts']) / total,
                'validated_queries': result['validated_queries'],
                'queries_with_selected_target_in_plan': result['queries_with_selected_target_in_plan'],
                'build_wall_seconds': deployment['build_wall_seconds']})
            save(self.root / 'results.json', {'configuration': cfg, 'histories': self.histories, 'results': rows})
            save(self.root / 'runtime-model-cost-audit.json', {'configurations': audits,
                'all_opened_database_scores_equal_metadata_model': all(a['all_costs_equal'] for a in audits.values()),
                'runtime_costs_used_to_reselect': False})
        self.verify_inputs()
        guard.verify(full=True)
        campaign.require_snapshot(source_database, source_cfg['database_snapshot'])
        unique = [baseline] + [pair[0] for pair in measured.values()]
        completed = {'status': 'passed' if all(a['all_costs_equal'] for a in audits.values()) else 'cost_alignment_failed',
            'method_budget_cases': len(rows), 'unique_catalogs': len(unique),
            'validated_query_cases': sum(r['validated_queries'] for r in rows),
            'executed_samples': sum(len(q['samples']) for result in unique for q in result['queries'].values()),
            'all_typed_results_match_baseline': True, 'all_actual_storage_within_budget': True,
            'all_opened_database_scores_equal_metadata_model': all(a['all_costs_equal'] for a in audits.values()),
            'universal_semantic_equivalence_of_all_generated_plans': 'not_claimed',
            'evidence_sha256': {str(p): campaign.file_hash(p) for p in
                (self.root / 'results.json', self.root / 'runtime-model-cost-audit.json', self.root / 'final-selection.json')}}
        save(self.root / 'measurement-complete.json', completed)
        with (self.root / 'results.csv').open('w') as stream:
            fields = ['history', 'budget_bytes', 'method', 'selected_count', 'storage_bytes', 'actual_storage_bytes',
                'complete_plan_cost', 'weighted_total_seconds', 'speedup', 'validated_queries', 'configuration_id']
            writer = csv.DictWriter(stream, fields, extrasaction='ignore')
            writer.writeheader()
            writer.writerows(rows)
        if completed['status'] != 'passed':
            raise ValueError('Opened-database plan costs differ from metadata; see runtime-model-cost-audit.json')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--stage', choices=['reprice', 'select', 'measure', 'all'], default='all')
    parser.add_argument('--workers', type=int, default=4)
    parser.add_argument('--timeout', type=int, default=300)
    parser.add_argument('--exact-timeout', type=int, default=3600)
    parser.add_argument('--max-rounds', type=int, default=10)
    args = parser.parse_args(argv)
    if min(args.workers, args.timeout, args.exact_timeout, args.max_rounds) <= 0:
        parser.error('Worker counts, timeouts and refinement rounds must be positive')
    experiment = Experiment(args)
    for stage in ('reprice', 'select', 'measure'):
        if args.stage in (stage, 'all'):
            campaign.event(stage)
            getattr(experiment, stage)()


if __name__ == '__main__':
    main()
