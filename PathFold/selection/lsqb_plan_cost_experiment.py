"""LSQB selection prices generated plans; implicit rewriting only validates selections.

The estimator plans explicit generated queries with rewrite disabled. Selection
does not call the rewrite probe or import prices from its output. Validation is
a separate, read-only gate: a discrepancy is saved, not used to silently change
the finite model or the selected indexes.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from fractions import Fraction
import json
import os
from pathlib import Path
import subprocess
import time

import yaml

from . import hetionet_implicit_campaign as campaign
from .check_automatic_rewrites import candidate_catalog
from .count_graph_semantics import build_count_catalog
from .estimate import priced_problem
from .generated_costs import batch_costs, completed_preparation, catalog_fills
from .generated_price_reuse import PriceReuse, storage_prices
from .hetionet_cost_choice_experiment import model_cost
from .lsqb_implicit_experiment import Experiment as ValidatedExecution, BUDGETS, HISTORIES, reweight, read
from .production_catalog_cost import schedule
from .select import METHODS, digest, save, solve_budgets
from .synthetic_history import write_history
from .verify_bound_count_semantics import Verifier
from myscripts.index_cost_preparation import cost_job
from myscripts.measure_index_runtime import EngineGuard


VERSION = 'lsqb-generated-plan-cost-separate-rewrite-validation-v1'


def alignment(problem, observed):
    """Compare without mutating model prices, alternatives, or selections."""
    queries = {q['id']: q for q in problem['queries']}
    rows, failures = [], []
    for (selected, qid), actual in sorted(observed.items()):
        query = queries[qid]
        expected = model_cost(query, selected)
        value = Fraction(str(actual['cost']))
        status = ('baseline_changed' if Fraction(str(actual['baseline_cost'])) != Fraction(str(query['baseline_cost']))
                  else 'implicit_more_expensive' if value > expected
                  else 'implicit_cheaper' if value < expected else 'aligned')
        witnesses = [p['id'] for p in query['plans']
                     if set(p['requires']) <= set(selected) and Fraction(str(p['cost'])) == expected]
        row = dict(selected=list(selected), query_id=qid, model_cost=str(expected),
                   production_cost=str(value), status=status, evidence=actual['evidence'],
                   generated_witnesses=witnesses, used_candidates=actual['used_candidates'])
        rows.append(row)
        if status != 'aligned':
            failures.append(row)
    return dict(status='cost_differences_require_diagnosis' if failures else 'passed', queries=rows, regressions=failures,
        checked_query_catalogs=len(rows), model_modified=False, selections_modified=False,
        rewrite_costs_used_for_selection=False, runtime_measurements_used_for_selection=False,
        comparison_is_not_causal_classification=True)


from .runtime_statistics_policy import source_policy


class Experiment(ValidatedExecution):
    def __init__(self, args):
        self.args, self.root, self.source = args, args.root.resolve(), args.source.resolve()
        self.library = args.engine.resolve()
        self.statistics_policy = source_policy(self.source)
        self.probe = self.library / 'check_index_rewrites'
        self.estimator = self.library / 'estimate_index_queries'
        os.environ['LD_LIBRARY_PATH'] = str(self.library)
        self.env = {**os.environ, 'NEUG_DISABLE_INDEX_REWRITE': '0'}
        self.env.pop('NEUG_INDEX_REWRITE_ALLOW_TARGETS', None)
        self.estimate_env = {**self.env, 'NEUG_DISABLE_INDEX_REWRITE': '1', 'NEUG_CARDINALITY_ESTIMATOR': 'selection'}
        self.guard, self.estimate_guard = EngineGuard(self.probe), EngineGuard(self.estimator)
        if any(self.library / 'libneug.so' not in g.paths for g in (self.guard, self.estimate_guard)):
            raise ValueError('Estimation and validation must load the frozen engine')
        self.schema, self.statistics = self.source / 'catalog/schema.yaml', self.source / 'catalog/statistics.json'
        self.enumeration = read(self.source / 'plans/native-enumeration.json')
        self.prepared = read(self.source / 'plans/prepared.json')
        self.builds = read(self.source / 'plans/native-builds.json')
        self.fills = catalog_fills(self.builds)
        self.queries, self.contexts, self.groups = schedule(self.enumeration, self.prepared)
        if set(self.queries) != {'q' + str(i) for i in range(1, 10)}:
            raise ValueError('LSQB requires original Q1-Q9 including Q5')
        if read(self.statistics).get('degree_statistics', {}).get('version') != 1:
            raise ValueError('Fresh source endpoint degree statistics required')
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
            if not (folder / 'history-design.json').exists():
                write_history(folder, list(self.queries.values()), distribution=name, total=100000, seed=20261103)
            self.histories[name] = read(folder / 'history-design.json')
        self.jobs = [cost_job({'id': 'baseline:' + qid, 'cypher': q['cypher'], 'wire_columns': True})
                     for qid, q in sorted(self.queries.items())]
        self.jobs += [cost_job({**job, 'wire_columns': True}) for job in self.prepared['jobs']]
        if len({j['id'] for j in self.jobs}) != len(self.jobs):
            raise ValueError('Duplicate explicit cost job identity')
        override = getattr(args, 'storage_prices', None)
        self.storage_path = Path(override).resolve() if override else None
        self.storage = storage_prices(self.source, self.storage_path,
            [candidate['id'] for candidate in self.enumeration['candidates']])
        prior_prices = getattr(args, 'reuse_prices_from', None)
        self.price_reuse = PriceReuse(prior_prices, self.estimate_guard.digest) if prior_prices else None
        files = [self.source / p for p in ('plans/native-enumeration.json', 'plans/native-builds.json',
            'plans/prepared.json', 'prepare/schema.yaml', 'prepare/statistics.json',
            'catalog/schema.yaml', 'catalog/statistics.json', 'catalog/completed.json',
            'experiment.json', 'plans/budget-admission.json', 'prepare/sources.json',
            'enumeration/budget/storage-estimates.json', 'enumeration/budget/storage-policy.json')]
        files += [self.library / 'snapshot.json']
        if self.storage_path:
            files.append(self.storage_path)
        files += [self.root / 'histories' / h / p for h in HISTORIES
                  for p in ('history-design.json', 'history-trace.jsonl')]
        code = [Path(__file__)] + [Path(__file__).with_name(p + '.py') for p in (
            'lsqb_implicit_experiment', 'hetionet_cost_choice_experiment', 'hetionet_implicit_campaign',
            'select', 'exact', 'optimizer', 'ranked_baselines', 'estimate', 'coverage', 'synthetic_history',
            'count_graph_semantics', 'verify_bound_count_semantics', 'check_automatic_rewrites',
            'production_catalog_cost', 'indexed', 'indexed_workload', 'generated_costs', 'generated_price_reuse',
            'lsqb_generated_validation', 'hetionet_generated_validation', 'materialization_provenance', 'runtime_statistics_policy')]
        code += [Path(__file__).resolve().parents[1] / 'myscripts' / (p + '.py') for p in (
            'index_execution_work_model', 'index_cost_preparation', 'index_execution_costs',
            'estimate_bi_index_costs', 'measure_index_runtime', 'index_runtime_batches', 'statistics_collection_options')]
        self.manifest = dict(version=VERSION, source=str(self.source), engine_digest=self.guard.digest,
            runtime_statistics_policy=self.statistics_policy,
            estimator_engine_digest=self.estimate_guard.digest, budgets_bytes=BUDGETS,
            methods=list(METHODS.values()), histories=list(HISTORIES), metadata_timeout_seconds=args.timeout,
            direct_cost_batch_timeout_seconds=args.estimate_timeout, direct_cost_batch_size=args.batch_size,
            exact_timeout_seconds=args.exact_timeout, explicit_cost_jobs=len(self.jobs),
            source_sha256={str(p): campaign.file_hash(p) for p in files},
            implementation_sha256={str(p): campaign.file_hash(p) for p in code},
            pricing='generated_explicit_complete_plan_no_implicit_rewrite_search',
            estimation_environment={'NEUG_DISABLE_INDEX_REWRITE': '1', 'NEUG_CARDINALITY_ESTIMATOR': 'selection'},
            validation_environment={'NEUG_DISABLE_INDEX_REWRITE': '0'},
            input_to_production='original_queries_and_registered_index_catalog_only',
            query_latencies_used_for_selection=False, rewrite_costs_used_for_selection=False,
            independent_price_reuse=self.price_reuse.provenance if self.price_reuse else None,
            storage_prices=str(self.storage_path) if self.storage_path else None,
            validation_may_modify_selection_model=False,
            fill_source_metadata_registered=True, fill_definitions_executed=False,
            storage_prior=('source-statistics budget bounds and physical allocation model' if self.storage_path
                           else 'fresh source-metadata estimates plus a common metadata allocation reserve'),
            historical_candidate_space_observations_used=False)
        campaign.immutable(self.root / 'manifest.json', self.manifest)

    def estimate_batch(self, number, jobs):
        folder = self.root / 'estimated/batches' / f'{number:04d}'
        request = dict(schema=str(self.schema), stats_path=str(self.statistics), queries=jobs,
                       catalog_fills=self.fills, checkpoint_every=64)
        campaign.immutable(folder / 'input.json', request)
        checkpoint = folder / 'completed.json'
        if checkpoint.exists():
            saved = read(checkpoint)
            if (saved['request_sha256'] != digest(request) or saved['engine_digest'] != self.estimate_guard.digest
                    or any(campaign.file_hash(folder / p) != value for p, value in saved['files_sha256'].items())):
                raise ValueError('Direct cost checkpoint changed: ' + str(folder))
            return read(folder / 'costs.json')
        started = time.monotonic()
        output = folder / 'result.json'
        evidence = ['result.json', 'costs.json']
        if self.price_reuse:
            costs = self.price_reuse.batch(number, request, folder)
            evidence.append('reuse.json')
        else:
            output.unlink(missing_ok=True)
            with (folder / 'probe.log').open('w') as log:
                subprocess.run([str(self.estimator), str(folder / 'input.json'), str(output)],
                    env=self.estimate_env, stdout=log, stderr=subprocess.STDOUT, check=True,
                    timeout=self.args.estimate_timeout)
            costs = batch_costs(jobs, read(output), fills=self.fills)
            save(folder / 'costs.json', costs)
        save(checkpoint, dict(request_sha256=digest(request), engine_digest=self.estimate_guard.digest,
            independent_prices_reused=bool(self.price_reuse),
            metadata_preparations=0 if self.price_reuse else len(jobs),
            elapsed_seconds=time.monotonic() - started, files_sha256={p: campaign.file_hash(folder / p)
                for p in evidence}))
        return costs

    def estimate(self):
        started = time.monotonic()
        batches = [self.jobs[i:i + self.args.batch_size] for i in range(0, len(self.jobs), self.args.batch_size)]
        costs = {}
        with ThreadPoolExecutor(max_workers=self.args.workers) as pool:
            futures = [pool.submit(self.estimate_batch, i, batch) for i, batch in enumerate(batches)]
            for done, future in enumerate(as_completed(futures), 1):
                costs.update(future.result())
                if done <= 3 or done % 10 == 0 or done == len(batches):
                    campaign.event('direct_plan_costs', completed_batches=done, total_batches=len(batches), priced_jobs=len(costs))
        self.verify_inputs()
        self.estimate_guard.verify(full=True)
        for job in self.prepared['jobs']:
            owner = self.prepared['job_records'][job['id']]['owner']
            if costs[job['id']]['wire_columns'] != costs['baseline:' + owner]['wire_columns']:
                raise ValueError('Generated plan changed output contract: ' + job['id'])
        storage = self.storage
        prepared = completed_preparation(self.prepared, self.queries, costs)
        problem = priced_problem(self.enumeration, prepared, storage, costs,
            provenance=dict(version=VERSION, pricing=self.manifest['pricing'],
                manifest_sha256=campaign.file_hash(self.root / 'manifest.json'),
                independent_price_reuse=self.price_reuse.provenance if self.price_reuse else None,
                production_rewrite_probe_used=False, runtime_measurements_used_for_selection=False))
        problem['cost_model_version'] = 'execution-work-v2'
        problem['execution_policy'].update(runtime_input='original_query_and_registered_index_set_only',
            selection_costs='generated_explicit_complete_query_plans', implicit_rewrite_is_validation_only=True)
        campaign.immutable(self.root / 'estimated/costs.json', costs)
        campaign.immutable(self.root / 'estimated/problem.json', problem)
        campaign.immutable(self.root / 'estimated/storage.json', storage)
        save(self.root / 'estimate-complete.json', dict(status='passed', priced_jobs=len(costs),
            generated_plans=len(self.prepared['pending_plans']), implicit_rewrite_searches=0,
            query_latencies_used=False, physical_builds=0, executed_queries=0,
            elapsed_seconds=time.monotonic() - started,
            reused_independent_prices=len(costs) if self.price_reuse else 0,
            metadata_preparations=0 if self.price_reuse else len(costs)))

    def select(self):
        problem = read(self.root / 'estimated/problem.json')
        folder = self.root / 'selection-rounds/0'
        campaign.immutable(folder / 'common-problem.json', problem)
        summary = []
        for history in HISTORIES:
            current = reweight(problem, self.histories[history]['counts'])
            campaign.immutable(folder / history / 'problem.json', current)
            rows = solve_budgets(current, BUDGETS, folder / history / 'selections', methods=tuple(METHODS),
                enumeration=self.enumeration, universe_mapping='exact', workers=1, time_limit=self.args.exact_timeout)
            if len(rows) != 20 or any(r['selection_status'] != 'completed' for r in rows):
                raise ValueError('Every selection requires a completed decision and OPT certificate')
            for row in rows:
                path = folder / history / 'selections' / str(row['budget_bytes']) / row['method'] / 'deployment-selection.json'
                summary.append({**row, 'history': history, 'selected': sorted(read(path)['selected']), 'decision': str(path)})
        campaign.immutable(folder / 'summary.json', summary)
        save(self.root / 'selection-complete.json', dict(status='passed', method_budget_cases=40,
            common_problem=str(folder / 'common-problem.json'), summary=str(folder / 'summary.json'),
            implicit_rewrite_searches=0, rewrite_costs_used_for_selection=False))
        self.verify_inputs()

    def validate(self):
        selection = read(self.root / 'selection-complete.json')
        if selection['status'] != 'passed' or selection['rewrite_costs_used_for_selection'] is not False:
            raise ValueError('Pure generated-plan selection must finish before rewrite validation')
        problem = read(selection['common_problem'])
        sets = {tuple(row['selected']): set(self.queries) for row in read(selection['summary'])}
        actual = self.catalogs(sets, 'selected-plans')
        audit = alignment(problem, actual)
        path = self.root / 'selection-rounds/0/production-alignment.json'
        save(path, audit)
        save(self.root / 'validation-complete.json', dict(status='compiled_all_selected_catalogs',
            alignment=str(path), alignment_sha256=campaign.file_hash(path),
            cost_differences=len(audit['regressions']), model_modified=False, selections_modified=False,
            cost_differences_are_not_semantic_proofs=True))
        campaign.immutable(self.root / 'final-selection.json', dict(
            status='passed' if not audit['regressions'] else 'cost_differences_require_diagnosis', round=0,
            common_problem=selection['common_problem'], summary=selection['summary'], method_budget_cases=40,
            unique_catalogs=len(sets), all_selected_query_scores_equal_model_costs=not audit['regressions'], alignment=str(path)))

    def measure(self):
        from .lsqb_generated_validation import measure
        return measure(self)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--engine', type=Path, required=True)
    parser.add_argument('--storage-prices', type=Path,
                        help='Independent space-budget estimates for the unchanged candidate pool')
    parser.add_argument('--reuse-prices-from', type=Path,
                        help='Reuse verified identical independent metadata requests and engine prices')
    parser.add_argument('--stage', choices=('estimate', 'select', 'validate', 'measure', 'all'), default='all')
    parser.add_argument('--workers', type=int, default=16)
    parser.add_argument('--batch-size', type=int, default=64)
    parser.add_argument('--estimate-timeout', type=int, default=600)
    parser.add_argument('--timeout', type=int, default=1800, help='Uniform deadline for selected-catalog validation')
    parser.add_argument('--exact-timeout', type=int, default=3600)
    args = parser.parse_args(argv)
    if min(args.workers, args.batch_size, args.estimate_timeout, args.timeout, args.exact_timeout) <= 0:
        parser.error('Timeouts and batch/worker counts must be positive')
    experiment = Experiment(args)
    for stage in ('estimate', 'select', 'validate', 'measure'):
        if args.stage in (stage, 'all'):
            campaign.event(stage)
            getattr(experiment, stage)()


if __name__ == '__main__':
    main()
