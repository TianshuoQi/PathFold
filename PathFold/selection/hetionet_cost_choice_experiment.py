"""Reprice frozen Hetionet candidates through actual implicit production plans.

The reprice/select stages use compiler metadata only. The measure stage is an
explicit separate operation that builds selected indexes and runs originals.
Every stage preserves the original campaign and records its input hashes.
"""
import argparse
import copy
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from fractions import Fraction
import json
import os
from pathlib import Path
import subprocess

import yaml

from . import hetionet_implicit_campaign as campaign
from .check_automatic_rewrites import candidate_catalog
from .count_graph_semantics import build_count_catalog, exact_graph_isomorphism
from .hetionet_rewrite_rerun import clone_checked, compare_signatures
from .materialization_provenance import recheck_hashes, validate_source
from .select import METHODS, digest, save, solve_budgets
from .verify_bound_count_semantics import Verifier, original_scope_graph, statement_state, verify_query
from myscripts.index_execution_work_model import estimate as execution_estimate
from myscripts.index_execution_work_model import validated_work
from myscripts.measure_index_runtime import EngineGuard, StorageBudgetExceeded


VERSION = 'hetionet-production-cost-choice-v2-degree-statistics'
BUDGETS = [0, 2000000, 8000000, 32000000, 128000000]


def read(path):
    return json.loads(Path(path).read_text())


def score(row, *, baseline=False):
    """Use the same strict production-cost adapter as explicit cost requests."""
    prefix = 'baseline_' if baseline else ''
    return execution_estimate({'ok': True,
        'logical_plan_stage': row.get('logical_plan_stage'),
        'execution_cost': row.get(prefix + 'execution_cost'),
        'cardinality': row.get(prefix + 'cardinality')}, '', None)['work']


def validate_catalog_score(row):
    cost, baseline = score(row), score(row, baseline=True)
    if not row.get('candidate_ids') and cost != baseline:
        raise ValueError('Unused indexes changed the original plan cost: ' + row['id'])
    search = row.get('index_rewrite_search') or {}
    if search.get('compared') and search.get('original_work') != baseline:
        raise ValueError('Production search original_work differs from the independent baseline: ' + row['id'])
    return cost, baseline


def model_cost(query, selected):
    selected = set(selected)
    return min([Fraction(str(query['baseline_cost']))] + [Fraction(str(plan['cost']))
        for plan in query['plans'] if set(plan['requires']) <= selected])


def revised_problem(old, prices, baseline):
    """Keep all candidates and price each finite catalog on its original query."""
    result = copy.deepcopy(old)
    for query in result['queries']:
        qid = query['id']
        query['baseline_cost'] = baseline[qid]['cost']
        for plan in query['plans']:
            key = (tuple(sorted(set(plan['requires']))), qid)
            plan['cost'] = prices[key]['cost']
            plan['production_cost_evidence'] = prices[key]['evidence']
    result.update(cost_unit='estimated_execution_work', cost_model_version='execution-work-v2',
        execution_policy={'kind': 'one_fixed_plan_per_shared_query',
            'runtime_input': 'original_query_and_registered_index_set_only',
            'selection_costs': 'production_implicit_plan_for_each_available_required_catalog',
            'parameter_specific_oracle_minima': False, 'runtime_measurements_used_for_selection': False,
            'costs': 'estimated_execution_work'},
        model_provenance={'version': VERSION, 'source_model': old.get('model_provenance', {}),
            'cost_preparation': 'execution_preparation', 'pricing': 'production_implicit_original_query',
            'storage': 'unchanged_calibrated_source_candidate_storage',
            'runtime_measurements_used_for_selection': False})
    result['plan_fingerprint'] = digest(result['queries'])
    result['cost_coverage'].update(scope='all_supplied_original_query_and_required_catalog_pairs',
                                  production_plans_semantically_verified=True)
    return result


def reconcile(problem, actual):
    """Reject search regressions and add newly observed cheaper legal catalogs.

    The optimizer's finite objective is min over available required subsets.
    A deployed superset must honor that lower-cost witness. Lower actual costs
    extend the finite model, followed by a new solve and another complete audit.
    """
    result, rows, additions = copy.deepcopy(problem), [], []
    queries = {query['id']: query for query in result['queries']}
    regressions = []
    for (selected, qid), observed in sorted(actual.items()):
        query = queries[qid]
        expected, actual_cost = model_cost(query, selected), Fraction(str(observed['cost']))
        row = {'selected': list(selected), 'query_id': qid, 'model_cost': str(expected),
               'production_cost': str(actual_cost), 'evidence': observed['evidence']}
        if Fraction(str(observed['baseline_cost'])) != Fraction(str(query['baseline_cost'])):
            row['status'] = 'baseline_statistics_or_planning_changed'
            regressions.append(row)
        elif actual_cost > expected:
            row['status'] = 'production_search_missed_cheaper_available_plan'
            regressions.append(row)
        elif actual_cost < expected:
            row['status'] = 'new_cheaper_production_plan'
            required = tuple(observed.get('proved_requires', selected))
            if not set(required) <= set(selected):
                raise ValueError('Proved production requirements are outside the selected catalog')
            plan = {'id': 'production-catalog-' + digest([qid, required])[:24],
                'requires': list(required), 'explicit_views': list(observed.get('used_candidates', required)),
                'read_use_count': observed['rewrite_steps'], 'cost_scope': 'whole_query',
                'cost': observed['cost'], 'production_cost_evidence': observed['evidence'],
                'requires_evidence': observed.get('requires_evidence'),
                'requirement_scope': ('same_score_recompiled_actual_read_catalog'
                    if 'proved_requires' in observed else 'conservative_full_selected_catalog'),
                'semantic_check': 'bound_count_source_expansion_and_exact_graph_isomorphism'}
            existing = next((p for p in query['plans'] if p['id'] == plan['id']), None)
            if existing is None:
                query['plans'].append(plan)
                additions.append({'query_id': qid, **plan})
            elif existing['cost'] != plan['cost'] or existing['requires'] != plan['requires']:
                raise ValueError('Production catalog acquired inconsistent costs within one frozen engine')
        else:
            row['status'] = 'aligned'
        rows.append(row)
    result['plan_fingerprint'] = digest(result['queries'])
    if additions:
        result.setdefault('model_provenance', {}).setdefault('production_plan_extensions', []).extend(additions)
        result.setdefault('cost_coverage', {})['priced_plan_count'] = sum(len(q['plans']) for q in result['queries'])
    return result, {'status': 'failed' if regressions else 'extended' if additions else 'passed',
        'checked_query_catalogs': len(rows), 'regressions': regressions, 'additions': additions,
        'queries': rows, 'runtime_measurements_used_for_selection': False}


def runtime_cost_audit(problem, selected, measured):
    """Expose estimated-vs-actual catalog statistics; never declare them equal by fiat."""
    queries = {query['id']: query for query in problem['queries']}
    rows = []
    for qid, observation in measured['queries'].items():
        expected = model_cost(queries[observation['model_query_id']], selected)
        row = {'query_id': qid, 'model_query_id': observation['model_query_id'],
            'metadata_catalog_cost': str(expected), 'execution_cost': observation.get('execution_cost'),
            'index_rewrite_search': observation.get('index_rewrite_search')}
        try:
            actual = validated_work(observation.get('execution_cost'), observation.get('logical_plan_stage'))
            row.update(opened_database_catalog_cost=actual, delta=str(actual - expected),
                       status='equal' if actual == expected else 'different_statistics_or_plan')
        except ValueError as error:
            row.update(status='unknown', reason=str(error))
        rows.append(row)
    return {'selected': list(selected), 'queries': rows,
        'all_costs_equal': all(row['status'] == 'equal' for row in rows),
        'unknown_cost_count': sum(row['status'] == 'unknown' for row in rows),
        'comparison': 'hypothetical_catalog_estimates_vs_opened_database_statistics_and_actual_implicit_plan',
        'runtime_costs_used_to_reselect': False}


def reuse_materialization(source, selected, folder, budget, builds, measurement_engine, *, prior_roots=()):
    """Clone a matching completed physical layout, retaining its original owner."""
    selected = sorted(selected)
    choices, prior, prior_path = [], None, None
    result_paths = [Path(root).resolve() / 'results.json' for root in prior_roots]
    result_paths.append(source / 'metadata-reserve/results.json')
    for prior_path in result_paths:
        prior = read(prior_path)
        choices = [row for row in prior['results'] if row.get('status') == 'passed'
                   and sorted(row.get('selected', [])) == selected
                   and row.get('actual_storage_bytes', 0) <= budget]
        if choices:
            break
    if not choices:
        return None
    old_folder = Path(choices[0]['configuration_path'])
    source_experiment_path = source / 'experiment.json'
    source_experiment = read(source_experiment_path)
    builds_sha256 = digest({cid: builds[cid] for cid in selected})
    proof = validate_source(old_folder, selected, builds_sha256,
        source_experiment.get('database'), source_experiment.get('database_snapshot'),
        source_experiment_path, prior_path)
    deployment, hashes = proof['deployment'], proof['source_json_sha256']
    actual_bytes = deployment['storage_bytes']
    if actual_bytes > budget:
        return None
    database = folder / 'database'
    clone_checked(old_folder / 'database', database, deployment['database_snapshot'])
    recheck_hashes(hashes, proof['configuration_paths'])
    provenance = {'source_configuration': str(old_folder), 'source_json_sha256': hashes,
        'source_experiment': str(source_experiment_path.resolve()),
        'source_campaign_results': str(prior_path.resolve()),
        'source_database': source_experiment['database'],
        'source_database_snapshot_sha256': digest(source_experiment['database_snapshot']),
        'source_materialization_engine_digest': proof['materialization_engine_digest'],
        'source_measurement_engine_digest': proof['measurement_engine_digest'],
        'measurement_engine_digest': measurement_engine, 'selected': selected,
        'builds_sha256': builds_sha256, 'actual_storage_bytes': actual_bytes,
        'timing_samples_reused': False}
    campaign.immutable(folder / 'reuse.json', provenance)
    campaign.immutable(folder / 'selected.json', {'selected': selected,
        'engine_digest': measurement_engine, 'builds_sha256': builds_sha256})
    current = {**deployment, 'database_snapshot': campaign.database_snapshot(database),
        'materialization_reused': True, 'source_configuration': str(old_folder),
        'historical_build_wall_seconds': deployment.get('historical_build_wall_seconds', deployment['build_wall_seconds']),
        'build_wall_seconds': 0}
    campaign.immutable(folder / 'build-complete.json', current)
    return database, current


class Experiment:
    def __init__(self, args):
        self.args, self.source, self.root = args, args.source.resolve(), args.root.resolve()
        if self.source == self.root or self.source in self.root.parents or self.root in self.source.parents:
            raise ValueError('The corrected experiment must be separate from the frozen source campaign')
        self.root.mkdir(parents=True, exist_ok=True)
        self.probe, self.library = args.probe.resolve(), args.library.resolve()
        os.environ['LD_LIBRARY_PATH'] = str(self.library)
        self.env = {**os.environ, 'NEUG_DISABLE_INDEX_REWRITE': '0'}
        self.env.pop('NEUG_INDEX_REWRITE_ALLOW_TARGETS', None)
        self.guard = EngineGuard(self.probe)
        if self.library / 'libneug.so' not in self.guard.paths:
            raise ValueError('Probe did not resolve the requested frozen library')
        self.schema = self.source / 'catalog/schema.yaml'
        self.statistics = self.source / 'catalog/statistics.json'
        observed_statistics = getattr(args, 'base_statistics', None)
        if observed_statistics is not None:
            from .production_catalog_cost import with_observed_degree_statistics
            combined = with_observed_degree_statistics(read(self.statistics), read(observed_statistics),
                base_reference=read(self.source / 'prepare/statistics.json'))
            self.statistics = self.root / 'input-statistics.json'
            campaign.immutable(self.statistics, combined)
        if read(self.statistics).get('degree_statistics', {}).get('version') != 1:
            raise ValueError('execution-work-v2 experiment requires fresh degree statistics; pass --base-statistics')
        self.files = [self.source / relative for relative in (
            'plans/native-enumeration.json', 'plans/native-builds.json', 'plans/prepared.json',
            'metadata-reserve/problem.json', 'metadata-reserve/storage-adjustments.json',
            'metadata-reserve/results.json',
            'prepare/schema.yaml', 'prepare/statistics.json', 'catalog/schema.yaml', 'catalog/statistics.json',
            'workload.json', 'experiment.json', 'baseline/validated.json')]
        if observed_statistics is not None:
            self.files.extend([Path(observed_statistics).resolve(), self.statistics])
        for prior_root in getattr(args, 'reuse_materializations', []):
            self.files.append(Path(prior_root).resolve() / 'results.json')
        code = [Path(__file__), Path(__file__).with_name('materialization_provenance.py'),
            Path(__file__).with_name('production_catalog_cost.py'), Path(__file__).with_name('verify_bound_count_semantics.py'),
            Path(__file__).with_name('count_graph_semantics.py'), Path(__file__).with_name('select.py'),
            Path(__file__).with_name('exact.py'), Path(__file__).with_name('optimizer.py'),
            Path(__file__).with_name('check_automatic_rewrites.py'),
            Path(__file__).resolve().parents[1] / 'myscripts/index_execution_work_model.py']
        manifest = {'version': VERSION, 'source': str(self.source), 'probe': str(self.probe),
            'engine_digest': self.guard.digest, 'budgets_bytes': BUDGETS, 'methods': list(METHODS),
            'statistics_path': str(self.statistics),
            'reuse_materialization_roots': [str(Path(p).resolve()) for p in getattr(args, 'reuse_materializations', [])],
            'source_sha256': {str(p): campaign.file_hash(p) for p in self.files},
            'implementation_sha256': {str(p): campaign.file_hash(p) for p in code},
            'compiler_environment': {k: v for k, v in self.env.items() if k.startswith('NEUG_')},
            'input_to_production': 'original_queries_and_registered_index_catalogs_only',
            'query_latencies_used_for_selection': False}
        campaign.immutable(self.root / 'manifest.json', manifest)
        self.manifest = manifest
        self.enumeration = read(self.source / 'plans/native-enumeration.json')
        self.builds = read(self.source / 'plans/native-builds.json')
        self.old = read(self.source / 'metadata-reserve/problem.json')
        self.prepared = read(self.source / 'plans/prepared.json')
        self.queries = {q['id']: q for q in self.enumeration['input']['queries']}
        self.workload = read(self.source / 'workload.json')
        if len(self.queries) != 26 or len(self.enumeration['candidates']) != 258:
            raise ValueError('Expected the frozen Hetionet 26-query, 258-candidate pool')
        if sum(q['count'] for q in self.workload) != 100000:
            raise ValueError('Expected the authorized 100,000-request weighted workload')
        candidate_ids = {candidate['id'] for candidate in self.enumeration['candidates']}
        if candidate_ids != {candidate['id'] for candidate in self.old['candidates']} or candidate_ids != set(self.builds):
            raise ValueError('Frozen model, builds and enumeration candidate identities differ')
        prepared_plans = {plan['id']: plan for plan in self.prepared['pending_plans']}
        model_plans = {plan['id']: plan for q in self.old['queries'] for plan in q['plans']}
        if set(model_plans) != set(prepared_plans) or any(set(plan['requires']) != set(prepared_plans[pid]['requires'])
                                                        for pid, plan in model_plans.items()):
            raise ValueError('Frozen model and prepared complete-plan identities differ')
        for q in self.old['queries']:
            original = next(w for w in self.workload if w['model_query_id'] == q['id'])
            if Fraction(str(q['frequency'])) != Fraction(original['count'], 100000):
                raise ValueError('Model and runtime workload weights differ')
            if original['cypher'] != self.queries[q['id']]['cypher']:
                raise ValueError('Runtime and cost original query texts differ')
        base_schema = yaml.safe_load((self.source / 'prepare/schema.yaml').read_text())
        self.verifier = Verifier(build_count_catalog(self.enumeration, self.builds), base_schema)
        self.original_graphs = {qid: self.verifier.canonical_graph(original_scope_graph(self.enumeration, qid))
                                for qid in self.queries}
        self.definitions = {}
        for candidate in self.enumeration['candidates']:
            cid = candidate['id']
            _, definition = candidate_catalog(base_schema, candidate, self.builds[cid])
            self.definitions[cid] = {**definition, 'id': cid}

    def verify_inputs(self):
        self.guard.verify(full=True)
        for path, expected in self.manifest['source_sha256'].items():
            if campaign.file_hash(path) != expected:
                raise ValueError('Frozen source artifact changed: ' + path)
        for path, expected in self.manifest['implementation_sha256'].items():
            if campaign.file_hash(path) != expected:
                raise ValueError('Experiment implementation changed during run: ' + path)

    def catalog(self, selected, query_ids, phase):
        selected, query_ids = tuple(sorted(set(selected))), sorted(set(query_ids))
        folder = self.root / phase / 'catalogs' / digest([selected, query_ids])[:24]
        request = {'stats_path': str(self.statistics),
            'candidates': [self.definitions[cid] for cid in selected],
            'queries': [{key: self.queries[qid][key] for key in ('id', 'cypher', 'parameter_types')
                         if key in self.queries[qid]} for qid in query_ids]}
        folder.mkdir(parents=True, exist_ok=True)
        campaign.immutable(folder / 'input.json', request)
        output, checkpoint = folder / 'result.json', folder / 'completed.json'
        if checkpoint.exists():
            saved = read(checkpoint)
            verification = read(folder / 'verification.json')
            if (saved['request_sha256'] != digest(request)
                    or saved['result_sha256'] != campaign.file_hash(output)
                    or saved['verification_sha256'] != campaign.file_hash(folder / 'verification.json')
                    or verification['semantic_proof_sha256'] != campaign.file_hash(folder / 'semantic-proof.json')):
                raise ValueError('Production-cost checkpoint changed: ' + str(folder))
            return selected, verification['queries']
        output.unlink(missing_ok=True)
        with (folder / 'probe.log').open('w') as log:
            subprocess.run([str(self.probe), '--compile-only', '--schema', str(self.schema),
                '--input', str(folder / 'input.json'), '--output', str(output)],
                env=self.env, stdout=log, stderr=subprocess.STDOUT, check=True, timeout=self.args.timeout)
        raw = read(output)
        if (raw.get('complete') is not True or raw.get('compile_only') is not True
                or raw.get('opens_database') is not False or raw.get('executes_queries') is not False
                or raw.get('executes_fills') is not False or sorted(raw.get('catalog_candidate_ids', [])) != list(selected)
                or sorted(q['id'] for q in raw.get('queries', [])) != query_ids):
            raise ValueError('Incomplete or incorrect compile-only production cost catalog: ' + str(folder))
        observed, proofs = {}, {}
        for row in raw['queries']:
            qid = row['id']
            if not row.get('planned') or not row.get('output_contract_preserved'):
                raise ValueError('Production preparation/output contract failed: ' + str(folder) + '/' + qid)
            original = self.verifier.canonical_graph(statement_state(row['bound_rewrite_trace']['before'])['graph'])
            if exact_graph_isomorphism(original, self.original_graphs[qid]) is None:
                raise ValueError('Bound original differs from the independently checked query graph')
            proof = verify_query(row, self.verifier)
            cost, baseline_cost = validate_catalog_score(row)
            proofs[qid] = proof
            observed[qid] = {'cost': cost, 'baseline_cost': baseline_cost,
                'used_candidates': row.get('candidate_ids', []), 'rewrite_steps': len(proof['steps']),
                'evidence': str(folder), 'semantic_status': proof['status'],
                'index_rewrite_search': row.get('index_rewrite_search')}
        save(folder / 'semantic-proof.json', {'queries': proofs})
        save(folder / 'verification.json', {'queries': observed, 'semantic_proof_sha256':
                                            campaign.file_hash(folder / 'semantic-proof.json')})
        save(checkpoint, {'request_sha256': digest(request), 'result_sha256': campaign.file_hash(output),
                         'verification_sha256': campaign.file_hash(folder / 'verification.json')})
        return selected, observed

    def catalogs(self, groups, phase):
        result = {}
        with ThreadPoolExecutor(max_workers=self.args.workers) as pool:
            futures = {pool.submit(self.catalog, ids, qids, phase): ids for ids, qids in groups.items()}
            for done, future in enumerate(as_completed(futures), 1):
                selected, observed = future.result()
                result.update({(selected, qid): row for qid, row in observed.items()})
                if done <= 3 or done % 25 == 0 or done == len(groups):
                    campaign.event('production_cost_catalogs', phase=phase, completed=done, total=len(groups))
        self.verify_inputs()
        return result

    def reprice(self):
        groups = defaultdict(set)
        for query in self.old['queries']:
            for plan in query['plans']:
                groups[tuple(sorted(set(plan['requires'])))].add(query['id'])
        if sum(len(q['plans']) for q in self.old['queries']) != 2769:
            raise ValueError('Expected the frozen 2,769-plan finite model')
        groups[()] = set(self.queries)
        prices = self.catalogs(groups, 'pricing')
        baseline = {qid: prices[((), qid)] for qid in self.queries}
        for (selected, qid), observed in prices.items():
            if observed['baseline_cost'] != baseline[qid]['cost']:
                raise ValueError('Baseline score depends on registered candidate catalog: ' + qid)
        problem = revised_problem(self.old, prices, baseline)
        problem['model_provenance']['manifest_sha256'] = campaign.file_hash(self.root / 'manifest.json')
        campaign.immutable(self.root / 'estimated/problem.json', problem)
        campaign.immutable(self.root / 'workload.json', self.workload)
        save(self.root / 'reprice-complete.json', {'status': 'passed', 'catalog_count': len(groups),
            'query_catalog_count': len(prices), 'original_plan_count': 2769,
            'semantic_proofs_passed': len(prices), 'problem_sha256': digest(problem),
            'executes_queries': False, 'executes_fills': False})

    def select(self):
        problem = read(self.root / 'estimated/problem.json')
        for iteration in range(self.args.max_rounds):
            folder = self.root / 'selection-rounds' / str(iteration)
            campaign.immutable(folder / 'problem.json', problem)
            solve_budgets(problem, BUDGETS, folder / 'selections', methods=tuple(METHODS),
                enumeration=self.enumeration, universe_mapping='exact', workers=1,
                time_limit=self.args.exact_timeout)
            selections = read(folder / 'selections/selection-summary.json')
            if len(selections) != 20 or any(row['selection_status'] != 'completed' for row in selections):
                raise ValueError('All 20 selections, including strict exact-optimum certificates, must complete')
            selected_sets = {}
            for row in selections:
                decision = read(folder / 'selections' / str(row['budget_bytes']) / row['method'] / 'deployment-selection.json')
                selected_sets[tuple(sorted(decision['selected']))] = set(self.queries)
            actual = self.catalogs(selected_sets, 'selected-plans')
            # An observed full catalog may contain unused indexes. A cheaper
            # production alternative needs only its actual read set if compiling
            # that smaller catalog independently reproduces the identical score.
            queries = {q['id']: q for q in problem['queries']}
            witness_groups = defaultdict(set)
            for (selected, qid), observation in actual.items():
                used = tuple(sorted(observation['used_candidates']))
                if observation['cost'] < model_cost(queries[qid], selected) and used != selected:
                    witness_groups[used].add(qid)
            witnesses = self.catalogs(witness_groups, 'required-witnesses') if witness_groups else {}
            for (selected, qid), observation in actual.items():
                used = tuple(sorted(observation['used_candidates']))
                witness = witnesses.get((used, qid))
                if used == selected:
                    observation.update(proved_requires=list(used), requires_evidence=observation['evidence'])
                elif witness and witness['cost'] == observation['cost']:
                    observation.update(proved_requires=list(used), requires_evidence=witness['evidence'])
            updated, audit = reconcile(problem, actual)
            save(folder / 'production-alignment.json', audit)
            if audit['regressions']:
                raise ValueError('Production search missed cheaper available modeled plans; see ' + str(folder / 'production-alignment.json'))
            if audit['status'] == 'passed':
                selection_link = self.root / 'selections'
                if selection_link.exists() or selection_link.is_symlink():
                    if selection_link.resolve() != (folder / 'selections').resolve():
                        raise ValueError('Published selection pointer belongs to another refinement round')
                else:
                    selection_link.symlink_to((folder / 'selections').relative_to(self.root), target_is_directory=True)
                campaign.immutable(self.root / 'final-selection.json', {'status': 'passed', 'round': iteration,
                    'problem': str(folder / 'problem.json'), 'selections': str(folder / 'selections'),
                    'problem_sha256': digest(problem), 'production_alignment': str(folder / 'production-alignment.json'),
                    'all_selected_query_scores_equal_model_costs': True, 'method_budget_cases': 20})
                return
            problem = updated
        raise ValueError('Selected catalog model did not stabilize within max_rounds; no measurement is authorized by this script')

    def measure(self):
        final = read(self.root / 'final-selection.json')
        if final.get('status') != 'passed' or final.get('all_selected_query_scores_equal_model_costs') is not True:
            raise ValueError('A stable production/model alignment audit is required before measuring')
        runner = self.args.runner.resolve()
        guard = EngineGuard(runner)
        if self.library / 'libneug.so' not in guard.paths:
            raise ValueError('Runner did not resolve the same frozen production library')
        cfg = {**read(self.source / 'experiment.json'), 'runner': str(runner), 'engine_digest': guard.digest,
            'cost_model_version': 'execution-work-v2', 'source_campaign': str(self.source),
            'source_final_selection': final, 'timing_samples_reused': False}
        campaign.immutable(self.root / 'experiment.json', cfg)
        source_base = self.source / 'prepare/base-db'
        base = self.root / 'baseline/database'
        clone_checked(source_base, base, read(self.source / 'prepare/base-db-snapshot.json'))
        baseline = campaign.measure(cfg, base, self.root / 'baseline', self.workload, guard, {})
        oracle = read(self.source / 'baseline/validated.json')
        compare_signatures(baseline, oracle)
        rows, measured = [], {}
        cost_audits = {}
        problem = read(final['problem'])
        cost_audits['no-index'] = runtime_cost_audit(problem, [], baseline)
        selected_root = Path(final['selections'])
        for summary in read(selected_root / 'selection-summary.json'):
            budget, method = summary['budget_bytes'], summary['method']
            selected = sorted(read(selected_root / str(budget) / method / 'deployment-selection.json')['selected'])
            cid = digest(selected)[:20] if selected else 'no-index'
            if selected and cid not in measured:
                folder = self.root / 'configurations' / cid
                try:
                    reusable = reuse_materialization(self.source, selected, folder, budget, self.builds, guard.digest,
                        prior_roots=getattr(self.args, 'reuse_materializations', ()))
                    database, deployment = reusable or campaign.deploy(cfg, base, self.builds, selected, folder, budget, guard)
                except StorageBudgetExceeded:
                    raise ValueError('Actual index storage exceeds Budget; preserve evidence and recalibrate before comparison')
                result = campaign.measure(cfg, database, folder / 'measurements', self.workload, guard,
                                          campaign.targets(self.builds, selected), baseline=baseline)
                compare_signatures(result, oracle)
                measured[cid] = (result, deployment)
                cost_audits[cid] = runtime_cost_audit(problem, selected, result)
            result, deployment = measured[cid] if selected else (baseline, {'storage_bytes': 0, 'build_wall_seconds': 0})
            if deployment['storage_bytes'] > budget:
                raise ValueError('Reused selected-set deployment exceeds the current Budget')
            rows.append({'budget_bytes': budget, 'method': method, 'status': 'passed',
                'selected_count': len(selected), 'selected': selected, 'configuration_id': cid,
                'configuration_path': str(self.root / 'configurations' / cid if selected else self.root / 'baseline'),
                'estimated_storage_bytes': float(Fraction(str(summary['storage_bytes']))),
                'actual_storage_bytes': deployment['storage_bytes'],
                'materialization_reused': deployment.get('materialization_reused', False),
                'weighted_total_seconds': result['weighted_total_ms'] / 1000,
                'weighted_average_ms': result['weighted_total_ms'] / 100000,
                'speedup': baseline['weighted_total_ms'] / result['weighted_total_ms'],
                'queries_with_selected_target_in_plan': result['queries_with_selected_target_in_plan'],
                'validated_queries': result['validated_queries'],
                'model_gain_ratio_to_opt': summary['gain_ratio_to_complete_plan_optimum'],
                'model_complete_plan_cost': summary['complete_plan_cost'],
                'selection_wall_seconds': summary['selection_wall_seconds'],
                'build_wall_seconds': deployment['build_wall_seconds']})
            campaign.report(self.root, cfg, rows, baseline)
            save(self.root / 'runtime-model-cost-audit.json', {'configurations': cost_audits,
                'runtime_costs_used_to_reselect': False,
                'all_opened_database_scores_equal_metadata_model': all(a['all_costs_equal'] for a in cost_audits.values())})
        guard.verify(full=True)
        self.verify_inputs()
        evidence = [self.root / 'results.json', self.root / 'runtime-model-cost-audit.json',
            self.root / 'final-selection.json', self.root / 'baseline/validated.json']
        evidence += [self.root / 'configurations' / cid / name for cid in measured
                     for name in ('build-complete.json', 'measurements/validated.json')]
        unique_results = [baseline] + [value[0] for value in measured.values()]
        save(self.root / 'measurement-complete.json', {'status': 'passed',
            'method_budget_cases': len(rows), 'validated_query_case_count': sum(row['validated_queries'] for row in rows),
            'unique_configurations_including_baseline': len(unique_results),
            'executed_samples': sum(len(q['samples']) for result in unique_results for q in result['queries'].values()),
            'all_result_signatures_match_frozen_baseline': True,
            'all_actual_storage_within_budget': all(row['actual_storage_bytes'] <= row['budget_bytes'] for row in rows),
            'all_metadata_production_scores_equal_selected_model': True,
            'all_opened_database_scores_equal_metadata_model': all(a['all_costs_equal'] for a in cost_audits.values()),
            'unknown_opened_database_score_count': sum(a['unknown_cost_count'] for a in cost_audits.values()),
            'files_sha256': {str(path): campaign.file_hash(path) for path in evidence}})


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--probe', type=Path, required=True)
    parser.add_argument('--library', type=Path, required=True)
    parser.add_argument('--runner', type=Path)
    parser.add_argument('--base-statistics', type=Path, help='New-engine source statistics, including typed degree synopsis')
    parser.add_argument('--reuse-materializations', type=Path, action='append', default=[],
                        help='Additional completed campaign roots to reuse physical indexes; timings remain fresh')
    parser.add_argument('--stage', choices=['reprice', 'select', 'measure', 'all'], default='reprice')
    parser.add_argument('--workers', type=int, default=4)
    parser.add_argument('--timeout', type=int, default=180)
    parser.add_argument('--exact-timeout', type=int, default=3600)
    parser.add_argument('--max-rounds', type=int, default=10)
    args = parser.parse_args(argv)
    if min(args.workers, args.timeout, args.exact_timeout, args.max_rounds) <= 0:
        parser.error('Worker counts, timeouts and refinement rounds must be positive')
    if args.stage in ('measure', 'all') and args.runner is None:
        parser.error('Measurement requires --runner')
    experiment = Experiment(args)
    if args.stage in ('reprice', 'all'):
        experiment.reprice()
    if args.stage in ('select', 'all'):
        experiment.select()
    if args.stage in ('measure', 'all'):
        experiment.measure()


if __name__ == '__main__':
    main()
