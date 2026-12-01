"""Price Hetionet's supplied complete plans without implicit rewrite search.

Selection consumes only explicit generated-query estimates and storage prices.
Historical implicit costs are permitted only in a separate diagnostic artifact.
This experiment neither imports historical timings nor changes its finite model
in response to the independent implicit-rewrite validation.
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
from .estimate import priced_problem
from .generated_costs import catalog_fills, batch_costs, completed_preparation
from .generated_price_reuse import PriceReuse, storage_prices
from .select import METHODS, digest, save, solve_budgets
from myscripts.index_cost_preparation import cost_job
from myscripts.measure_index_runtime import EngineGuard


VERSION = 'hetionet-generated-complete-plan-independent-cost-v1'
BUDGETS = [0, 2000000, 8000000, 32000000, 128000000]


def read(path):
    return json.loads(Path(path).read_text())


def hashes(paths):
    return {str(Path(p).resolve()): campaign.file_hash(p) for p in paths}


def verify_hashes(values):
    for path, expected in values.items():
        if campaign.file_hash(path) != expected:
            raise ValueError('Frozen input or implementation changed: ' + path)


class Experiment:
    def __init__(self, args):
        self.args = args
        self.root, self.source = args.root.resolve(), args.source.resolve()
        self.engine = args.engine.resolve()
        self.estimator = self.engine / 'estimate_index_queries'
        os.environ['LD_LIBRARY_PATH'] = str(self.engine)
        self.env = {**os.environ, 'NEUG_DISABLE_INDEX_REWRITE': '1'}
        self.env.pop('NEUG_INDEX_REWRITE_ALLOW_TARGETS', None)
        self.guard = EngineGuard(self.estimator)
        if self.engine / 'libneug.so' not in self.guard.paths:
            raise ValueError('Estimator must load the requested frozen engine')
        self.schema = self.source / 'catalog/schema.yaml'
        self.statistics = args.statistics.resolve()
        self.enumeration = read(self.source / 'plans/native-enumeration.json')
        self.prepared = read(self.source / 'plans/prepared.json')
        self.builds = read(self.source / 'plans/native-builds.json')
        self.fills = catalog_fills(self.builds)
        self.workload = read(self.source / 'workload.json')
        self.queries = {q['id']: q for q in self.enumeration['input']['queries']}
        if len(self.queries) != 26 or not self.enumeration['candidates'] or not self.prepared['pending_plans']:
            raise ValueError('Expected the original 26 Hetionet queries and a nonempty generated model')
        if sum(w['count'] for w in self.workload) != 100000:
            raise ValueError('Expected the authorized 100,000-request frequency distribution')
        if read(self.statistics).get('degree_statistics', {}).get('version') != 1:
            raise ValueError('Source-snapshot degree statistics are required')
        self.jobs = [cost_job({**q, 'id': 'baseline:' + qid, 'wire_columns': True})
                     for qid, q in sorted(self.queries.items())]
        self.jobs += [cost_job({**j, 'wire_columns': True}) for j in self.prepared['jobs']]
        if len({j['id'] for j in self.jobs}) != len(self.jobs):
            raise ValueError('Duplicate complete-query cost job identity')
        override = getattr(args, 'storage_prices', None)
        self.storage_path = Path(override).resolve() if override else None
        self.storage = storage_prices(self.source, self.storage_path,
            [candidate['id'] for candidate in self.enumeration['candidates']])
        prior_prices = getattr(args, 'reuse_prices_from', None)
        self.price_reuse = PriceReuse(prior_prices, self.guard.digest) if prior_prices else None
        inputs = [self.source / p for p in ('plans/native-enumeration.json', 'plans/native-builds.json',
            'plans/prepared.json', 'prepare/schema.yaml', 'prepare/statistics.json', 'catalog/schema.yaml',
            'catalog/statistics.json', 'catalog/completed.json', 'plans/budget-admission.json',
            'enumeration/budget/storage-estimates.json', 'enumeration/budget/storage-policy.json',
            'workload.json', 'experiment.json')]
        inputs += [self.statistics, self.engine / 'snapshot.json']
        if self.storage_path:
            inputs.append(self.storage_path)
        code = [Path(__file__), Path(__file__).with_name('estimate.py'),
                Path(__file__).with_name('generated_costs.py'),
                Path(__file__).with_name('generated_price_reuse.py')]
        code += [Path(__file__).resolve().parents[1] / 'myscripts' / (name + '.py') for name in
                 ('index_cost_preparation', 'index_execution_costs', 'index_execution_work_model',
                  'measure_index_runtime')]
        self.manifest = dict(version=VERSION, source=str(self.source), engine=str(self.engine),
            engine_digest=self.guard.digest, budgets_bytes=BUDGETS, methods=list(METHODS.values()),
            queries=len(self.queries), generated_plans=len(self.prepared['pending_plans']),
            explicit_cost_jobs=len(self.jobs), batch_size=args.batch_size,
            batch_timeout_seconds=args.estimate_timeout, source_sha256=hashes(inputs),
            implementation_sha256=hashes(code), pricing='explicit_generated_complete_queries',
            estimator_environment={'NEUG_DISABLE_INDEX_REWRITE': '1'},
            fill_metadata_registered=True, implicit_rewrite_searches_for_selection=0,
            rewrite_costs_used_for_selection=False, runtime_measurements_used_for_selection=False,
            historical_query_prices_used_for_selection=bool(self.price_reuse),
            independent_price_reuse=self.price_reuse.provenance if self.price_reuse else None,
            storage_prices=str(self.storage_path) if self.storage_path else None,
            storage_prior=('source-statistics budget bounds and physical allocation model' if self.storage_path
                           else 'fresh source-metadata estimates plus a common metadata allocation reserve'),
            historical_candidate_space_observations_used=False)
        campaign.immutable(self.root / 'manifest.json', self.manifest)
        campaign.immutable(self.root / 'workload.json', self.workload)

    def verify(self):
        self.guard.verify(full=True)
        verify_hashes(self.manifest['source_sha256'])
        verify_hashes(self.manifest['implementation_sha256'])

    def batch(self, number, jobs):
        folder = self.root / 'estimated/batches' / f'{number:04d}'
        request = dict(schema=str(self.schema), stats_path=str(self.statistics), queries=jobs,
                       catalog_fills=self.fills, checkpoint_every=64)
        campaign.immutable(folder / 'input.json', request)
        checkpoint = folder / 'completed.json'
        if checkpoint.exists():
            saved = read(checkpoint)
            if saved['request_sha256'] != digest(request) or saved['engine_digest'] != self.guard.digest:
                raise ValueError('Direct cost checkpoint identity changed')
            verify_hashes(saved['files_sha256'])
            return read(folder / 'costs.json')
        started = time.monotonic()
        output = folder / 'result.json'
        evidence = [output, folder / 'costs.json']
        if self.price_reuse:
            costs = self.price_reuse.batch(number, request, folder)
            evidence.append(folder / 'reuse.json')
        else:
            output.unlink(missing_ok=True)
            with (folder / 'probe.log').open('w') as log:
                subprocess.run([str(self.estimator), str(folder / 'input.json'), str(output)],
                               env=self.env, stdout=log, stderr=subprocess.STDOUT,
                               check=True, timeout=self.args.estimate_timeout)
            costs = batch_costs(jobs, read(output), fills=self.fills)
            save(folder / 'costs.json', costs)
        save(checkpoint, dict(request_sha256=digest(request), engine_digest=self.guard.digest,
            elapsed_seconds=time.monotonic() - started,
            independent_prices_reused=bool(self.price_reuse),
            metadata_preparations=0 if self.price_reuse else len(jobs),
            files_sha256=hashes(evidence)))
        return costs

    def estimate(self):
        started = time.monotonic()
        batches = [self.jobs[i:i + self.args.batch_size] for i in range(0, len(self.jobs), self.args.batch_size)]
        costs = {}
        with ThreadPoolExecutor(max_workers=self.args.workers) as pool:
            futures = [pool.submit(self.batch, number, batch) for number, batch in enumerate(batches)]
            for done, future in enumerate(as_completed(futures), 1):
                costs.update(future.result())
                campaign.event('direct_generated_plan_costs', completed_batches=done, total_batches=len(batches), priced_jobs=len(costs))
        for job in self.prepared['jobs']:
            owner = self.prepared['job_records'][job['id']]['owner']
            if costs[job['id']]['wire_columns'] != costs['baseline:' + owner]['wire_columns']:
                raise ValueError('Generated plan changes the wire output contract: ' + job['id'])
        self.verify()
        prepared = completed_preparation(self.prepared, self.queries, costs)
        storage = self.storage
        problem = priced_problem(self.enumeration, prepared, storage, costs,
            provenance=dict(version=VERSION, manifest_sha256=campaign.file_hash(self.root / 'manifest.json'),
                production_rewrite_probe_used=False, runtime_measurements_used_for_selection=False,
                historical_query_prices_used=bool(self.price_reuse),
                independent_price_reuse=self.price_reuse.provenance if self.price_reuse else None,
                fill_metadata_registered=True))
        problem['cost_model_version'] = 'execution-work-v2'
        problem['execution_policy'].update(selection_costs='generated_explicit_complete_query_plans',
            runtime_input='original_query_and_registered_index_set_only', implicit_rewrite_is_validation_only=True)
        campaign.immutable(self.root / 'estimated/costs.json', costs)
        campaign.immutable(self.root / 'estimated/problem.json', problem)
        campaign.immutable(self.root / 'estimated/storage.json', storage)
        save(self.root / 'estimate-complete.json', dict(status='passed', priced_jobs=len(costs),
            generated_plans=len(prepared['pending_plans']), implicit_rewrite_searches=0,
            physical_builds=0, executed_queries=0, elapsed_seconds=time.monotonic() - started,
            reused_independent_prices=len(costs) if self.price_reuse else 0,
            metadata_preparations=0 if self.price_reuse else len(costs)))

    def select(self):
        problem = read(self.root / 'estimated/problem.json')
        folder = self.root / 'selection-rounds/0'
        code = [Path(__file__).with_name(name + '.py') for name in
                ('select', 'exact', 'optimizer', 'ranked_baselines', 'coverage')]
        manifest = dict(problem_sha256=campaign.file_hash(self.root / 'estimated/problem.json'),
                        implementation_sha256=hashes(code), exact_timeout_seconds=self.args.exact_timeout)
        campaign.immutable(folder / 'manifest.json', manifest)
        rows = solve_budgets(problem, BUDGETS, folder / 'selections', methods=tuple(METHODS),
            enumeration=self.enumeration, universe_mapping='exact', workers=1, time_limit=self.args.exact_timeout)
        if len(rows) != 20 or any(row['selection_status'] != 'completed' for row in rows):
            raise ValueError('All 20 selections and five OPT certificates are required')
        summary = []
        for row in rows:
            decision = folder / 'selections' / str(row['budget_bytes']) / row['method'] / 'deployment-selection.json'
            summary.append({**row, 'selected': sorted(read(decision)['selected']), 'decision': str(decision)})
        campaign.immutable(folder / 'summary.json', summary)
        verify_hashes(manifest['implementation_sha256'])
        self.verify()
        self.validation_inputs(summary, problem)
        save(self.root / 'selection-complete.json', dict(status='passed', method_budget_cases=20,
            problem=str(self.root / 'estimated/problem.json'), summary=str(folder / 'summary.json'),
            implicit_rewrite_searches=0, rewrite_costs_used_for_selection=False,
            actual_execution_validation_pending=True))

    def validation_inputs(self, summary, problem):
        schema = yaml.safe_load((self.source / 'prepare/schema.yaml').read_text())
        definitions = {}
        for candidate in self.enumeration['candidates']:
            cid = candidate['id']
            _, definition = candidate_catalog(schema, candidate, self.builds[cid])
            definitions[cid] = {**definition, 'id': cid}
        jobs = {j['id']: j for j in self.prepared['jobs']}
        plans = {p['id']: p for p in self.prepared['pending_plans']}
        for selected in sorted({tuple(row['selected']) for row in summary}):
            folder = self.root / 'validation-inputs' / digest(selected)[:24]
            request = dict(stats_path=str(self.statistics), candidates=[definitions[cid] for cid in selected],
                queries=[{key: q[key] for key in ('id', 'cypher', 'parameter_types') if key in q}
                         for q in self.queries.values()])
            campaign.immutable(folder / 'implicit-input.json', request)
            witnesses = []
            for query in problem['queries']:
                cost = min([query['baseline_cost']] + [p['cost'] for p in query['plans'] if set(p['requires']) <= set(selected)])
                available = [p for p in query['plans'] if p['cost'] == cost and set(p['requires']) <= set(selected)]
                witnesses.append(dict(query_id=query['id'], expected_generated_cost=cost,
                    baseline_also_optimal=query['baseline_cost'] == cost,
                    generated_witnesses=[dict(plan_id=p['id'], requires=p['requires'],
                        query=jobs[plans[p['id']]['evidence']['components'][0]['job_id']]) for p in available]))
            campaign.immutable(folder / 'generated-witnesses.json', witnesses)

    def diagnose(self):
        historical = self.args.historical.resolve()
        direct = read(self.root / 'estimated/problem.json')
        old = read(historical / 'estimated/problem.json')
        old_queries = {q['id']: q for q in old['queries']}
        jobs = {p['id']: p['evidence']['components'][0]['job_id'] for p in self.prepared['pending_plans']}
        rows, baseline = [], []
        for query in direct['queries']:
            previous = old_queries[query['id']]
            baseline.append(dict(query_id=query['id'], direct_cost=query['baseline_cost'], historical_cost=previous['baseline_cost']))
            previous_plans = {p['id']: p for p in previous['plans']}
            for plan in query['plans']:
                old_plan = previous_plans[plan['id']]
                if set(plan['requires']) != set(old_plan['requires']):
                    raise ValueError('Historical plan catalog identity changed')
                rows.append(dict(query_id=query['id'], plan_id=plan['id'], job_id=jobs[plan['id']], requires=plan['requires'],
                    direct_cost=plan['cost'], historical_production_cost=old_plan['cost'],
                    delta=plan['cost'] - old_plan['cost'],
                    historical_evidence=old_plan.get('production_cost_evidence')))
        rows.sort(key=lambda row: abs(row['delta']), reverse=True)
        save(self.root / 'diagnostics/historical-production-comparison.json', dict(
            status='diagnostic_only_different_engine_and_plan_origin',
            caution='A catalog minimum from implicit search is not necessarily this explicit generated plan. Compare chosen witnesses before attributing any delta to statistics.',
            direct_manifest_sha256=campaign.file_hash(self.root / 'manifest.json'),
            historical_manifest_sha256=campaign.file_hash(historical / 'manifest.json'),
            historical_problem_sha256=campaign.file_hash(historical / 'estimated/problem.json'),
            historical_costs_used_for_selection=False, direct_model_modified=False,
            baseline_differences=sum(r['direct_cost'] != r['historical_cost'] for r in baseline), baselines=baseline,
            plans=len(rows), equal=sum(r['delta'] == 0 for r in rows),
            direct_more_expensive=sum(r['delta'] > 0 for r in rows), direct_cheaper=sum(r['delta'] < 0 for r in rows), rows=rows))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--engine', type=Path, required=True)
    parser.add_argument('--statistics', type=Path, required=True)
    parser.add_argument('--storage-prices', type=Path,
                        help='Independent space-budget estimates for the unchanged candidate pool')
    parser.add_argument('--reuse-prices-from', type=Path,
                        help='Reuse verified identical independent metadata requests and engine prices')
    parser.add_argument('--historical', type=Path)
    parser.add_argument('--workers', type=int, default=4)
    parser.add_argument('--batch-size', type=int, default=128)
    parser.add_argument('--estimate-timeout', type=int, default=600)
    parser.add_argument('--exact-timeout', type=int, default=3600)
    parser.add_argument('--stage', choices=('estimate', 'select', 'diagnose', 'all'), default='all')
    args = parser.parse_args(argv)
    experiment = Experiment(args)
    if args.stage in ('estimate', 'all'):
        experiment.estimate()
    if args.stage in ('select', 'all'):
        experiment.select()
    if args.stage in ('diagnose', 'all') and args.historical:
        experiment.diagnose()


if __name__ == '__main__':
    main()
