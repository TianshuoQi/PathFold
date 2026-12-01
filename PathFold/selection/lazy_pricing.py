"""On-demand pricing of complete plans with a reusable, content-addressed cost store.

Eager pricing (``generated_costs.estimate``) compiles every generated complete
plan before selection. Every solver here only reads the cost of a plan whose
dependency-closed requirements can be deployed: greedy evaluates exactly those
plan bundles, exact removes the others before solving, and the ranked
baselines only compare deployable selections. Whether a plan is deployable
depends on candidate sizes, conflicts and resource limits, never on prices.

This module therefore starts from an *unpriced skeleton* (the selection model
with every ``cost``/``baseline_cost`` removed), computes the demand set for a
budget, and prices only those jobs plus the query baselines. Plans outside the
demand set stay in ``unpriced_plans``; ``optimizer._Problem`` re-checks that
each of them is undeployable at the solved budget and refuses the model
otherwise, so a model priced for budget B can be solved at any budget <= B.

Each priced job is stored as one entry keyed by the content of everything the
planner reads: the estimator binaries and libraries, the catalog schema, the
statistics, the registered FILL definitions and the canonical cost job. Paths
and job IDs are excluded, so a later budget, a relocated archive or a new
generation run with an identical request reuses the entry without compiling.
"""
import argparse
import copy
from collections import defaultdict
import hashlib
import json
import os
from pathlib import Path
import subprocess
import time

from .generated_costs import (batch_costs, catalog_fills, complete_jobs, file_hash,
                              materialized_view_ids, price_batches, read)
from .optimizer import _Problem
from .select import digest, save


VERSION = 'on-demand-complete-plan-pricing-v1'
ENTRY_VERSION = 'cost-entry-v1'
SCOPES = ('materialized', 'required_views', 'full')
ENVIRONMENT = {'NEUG_DISABLE_INDEX_REWRITE': '1', 'NEUG_CARDINALITY_ESTIMATOR': 'selection'}


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False)


def sha256_text(text):
    return hashlib.sha256(text.encode()).hexdigest()


class CostEntries:
    """One JSON file per priced request, written atomically and never rewritten."""

    def __init__(self, root):
        self.root = Path(root)
        self.hits = self.misses = self.writes = 0

    @staticmethod
    def key(context, job):
        request = {k: v for k, v in job.items() if k != 'id'}
        return sha256_text(canonical(dict(version=ENTRY_VERSION, context=context, job=request)))

    def path(self, key):
        return self.root / 'entries' / key[:2] / (key + '.json')

    def get(self, key):
        path = self.path(key)
        if not path.is_file():
            self.misses += 1
            return None
        entry = read(path)
        if entry.get('key') != key or entry.get('version') != ENTRY_VERSION:
            raise ValueError('Corrupt cost entry: ' + str(path))
        self.hits += 1
        return entry['cost']

    def put(self, key, cost, evidence):
        path = self.path(key)
        if path.is_file():
            if read(path)['cost'] != cost:
                raise ValueError('Repricing changed a stored cost entry: ' + key)
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        pending = path.with_suffix('.json.%d.tmp' % os.getpid())
        pending.write_text(canonical(dict(version=ENTRY_VERSION, key=key, cost=cost, evidence=evidence)))
        pending.replace(path)
        self.writes += 1


def engine_identity(engine):
    """Content digest of the estimator and its resolved libraries (paths excluded)."""
    from myscripts.measure_index_runtime import EngineGuard
    guard = EngineGuard(engine)
    return guard, sha256_text(canonical(sorted(hashlib.sha256(p.read_bytes()).hexdigest()
                                               for p in guard.paths)))


def strip_prices(problem):
    """Return the unpriced skeleton of a priced (possibly post-processed) model."""
    skeleton = copy.deepcopy(problem)
    for query in skeleton['queries']:
        query.pop('baseline_cost', None)
        query['plans'] = [{k: v for k, v in plan.items() if k != 'cost'}
                          for plan in [*query.get('plans', []), *query.pop('unpriced_plans', [])]]
    skeleton['cost_coverage'] = dict(complete=False, scope='unpriced_skeleton',
        priced_job_count=0, priced_plan_count=0)
    skeleton.pop('on_demand_pricing', None)
    skeleton['pricing_state'] = 'unpriced_skeleton'
    return skeleton


def skeleton_from_generation(enumeration, prepared, storage, resource_schema=None, builds=None):
    """Assemble the model structure from generation output, without any price."""
    from .estimate import priced_problem, supplied_cost_job_ids
    if prepared.get('retained_online_version') or prepared.get('online_producer_jobs'):
        raise ValueError('On-demand pricing supports read-only complete requests only')
    queries = {q['id']: q for q in enumeration['input']['queries']}
    placeholder = {job: dict(work=0, cost_unit='estimated_execution_work')
                   for job in supplied_cost_job_ids(queries, prepared)}
    problem = priced_problem(enumeration, prepared, storage.get('storage', storage), placeholder,
                             provenance=dict(version=VERSION, structure_only=True))
    if resource_schema is not None:
        from .native_resources import apply_native_resources
        problem = apply_native_resources(problem, resource_schema, builds)
    return strip_prices(problem)


def demanded_plans(skeleton, budget):
    """Plans whose closed requirements are deployable at ``budget`` (None: all)."""
    plans = {(q['id'], p['id']): p for q in skeleton['queries'] for p in q['plans']}
    if budget is None:
        return set(plans)
    structure = _Problem({**{k: v for k, v in skeleton.items() if k not in ('queries', 'cost_coverage')},
                          'queries': [], 'budget_bytes': budget})
    feasible = {}
    demand = set()
    for key, plan in plans.items():
        required = structure.closure(structure.mask(plan['requires']))
        if required not in feasible:
            feasible[required] = not structure.violations(required)
        if feasible[required]:
            demand.add(key)
    return demand


class Scopes:
    """The catalog/statistics context each job is planned in, as in eager pricing."""

    def __init__(self, rule, paths, enumeration, builds, root):
        if rule not in SCOPES:
            raise ValueError('catalog scope must be one of ' + ', '.join(SCOPES))
        self.rule, self.paths, self.builds, self.root = rule, paths, builds, root
        self.fills = catalog_fills(builds)
        self.candidates = {c['id']: c for c in enumeration['candidates']}
        self.materialized = None
        self.catalogs = {}
        if rule != 'full' and 'materialized_statistics' in paths:
            import yaml
            self.base_schema = yaml.safe_load(paths['pricing_base_schema'].read_text())
            self.materialized = materialized_view_ids(self.base_schema, read(paths['statistics']),
                read(paths['materialized_statistics']), self.candidates, builds)
            if not self.materialized:
                raise ValueError('Materialized statistics contain no complete observations for candidate views')
        elif rule == 'required_views':
            raise ValueError('The required-views scope needs materialized statistics and a base schema')

    def views(self, required):
        if self.materialized is None:
            return None
        if self.rule == 'required_views' or set(required) <= self.materialized:
            return tuple(sorted(required))
        return None

    def context(self, views):
        """(schema path, statistics path, FILL definitions) for one scope."""
        if views is None:
            return self.paths['schema'], self.paths['statistics'], self.fills
        if views not in self.catalogs:
            import yaml
            from .check_automatic_rewrites import candidate_catalog
            schema = self.base_schema
            for view in views:
                schema, _ = candidate_catalog(schema, self.candidates[view], self.builds[view])
            folder = self.root / 'catalogs' / digest(views)[:24]
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / 'schema.yaml'
            path.write_text(yaml.safe_dump(schema, sort_keys=False))
            statistics = (self.paths['materialized_statistics'] if set(views) <= self.materialized
                          else self.paths['statistics'])
            self.catalogs[views] = (path, statistics,
                                    catalog_fills({view: self.builds[view] for view in views}))
        return self.catalogs[views]


def price(args):
    """Price the demand set of one budget, reusing stored entries."""
    started = time.monotonic()
    paths = {key: Path(getattr(args, key)).resolve() for key in
             ('skeleton', 'enumeration', 'prepared', 'builds', 'schema', 'statistics')}
    for key in ('materialized_statistics', 'pricing_base_schema'):
        if getattr(args, key, None) is not None:
            paths[key] = Path(getattr(args, key)).resolve()
    if ('materialized_statistics' in paths) != ('pricing_base_schema' in paths):
        raise ValueError('Materialized statistics require the base schema without candidate views')
    root, engine = Path(args.output).resolve(), Path(args.engine).resolve()
    if root.exists() and any(root.iterdir()):
        raise ValueError('Use a fresh on-demand pricing directory')
    root.mkdir(parents=True, exist_ok=True)
    environment = {**os.environ, **ENVIRONMENT}
    environment.pop('NEUG_INDEX_REWRITE_ALLOW_TARGETS', None)
    if (engine.parent / 'libneug.so').is_file():
        environment['LD_LIBRARY_PATH'] = str(engine.parent)
    guard, engine_digest = engine_identity(engine)
    input_hashes = {str(path): file_hash(path) for path in paths.values()}

    skeleton = read(paths['skeleton'])
    if skeleton.get('pricing_state') != 'unpriced_skeleton' or any(
            'baseline_cost' in q or q.get('unpriced_plans') or any('cost' in p for p in q['plans'])
            for q in skeleton['queries']):
        raise ValueError('Expected an unpriced skeleton (see strip/skeleton subcommands)')
    enumeration, prepared, builds = read(paths['enumeration']), read(paths['prepared']), read(paths['builds'])
    if prepared.get('retained_online_version') or prepared.get('online_producer_jobs'):
        raise ValueError('On-demand pricing supports read-only complete requests only')
    _, jobs = complete_jobs(enumeration, prepared)
    jobs = {job['id']: job for job in jobs}
    pending = {plan['id']: plan for plan in prepared['pending_plans']}
    records = prepared.get('job_records', {})

    demand_started = time.monotonic()
    budget = args.budget
    demand = demanded_plans(skeleton, budget)
    plan_jobs = {}
    for qid, pid in demand:
        components = pending[pid]['evidence']['components']
        if len(components) != 1 or components[0].get('owner', qid) != pending[pid]['query_id']:
            raise ValueError('Expected one complete single-query job per plan: ' + pid)
        plan_jobs[qid, pid] = components[0]['job_id']
    needed = {'baseline:' + q['id'] for q in skeleton['queries']} | set(plan_jobs.values())
    demand_seconds = time.monotonic() - demand_started

    scopes = Scopes(args.catalog_scope, paths, enumeration, builds, root)
    contexts, keys, grouped = {}, {}, defaultdict(list)
    store = CostEntries(args.cache)
    costs = {}
    for job_id in sorted(needed):
        required = () if job_id.startswith('baseline:') else records[job_id]['requires']
        views = scopes.views(required)
        if views not in contexts:
            schema, statistics, fills = scopes.context(views)
            contexts[views] = dict(engine=engine_digest, environment=ENVIRONMENT,
                schema_sha256=file_hash(schema), statistics_sha256=file_hash(statistics),
                catalog_fills=fills)
        keys[job_id] = CostEntries.key(contexts[views], jobs[job_id])
        cached = store.get(keys[job_id])
        if cached is None:
            grouped[views].append(jobs[job_id])
        else:
            costs[job_id] = cached
    batches = [(views, scope[start:start + args.batch_size])
               for views, scope in grouped.items() for start in range(0, len(scope), args.batch_size)]
    engine_seconds = []

    def batch(number, scoped_batch):
        views, chunk = scoped_batch
        folder = root / 'batches' / f'{number:04d}'
        schema, statistics, definitions = scopes.context(views)
        request = dict(schema=str(schema), stats_path=str(statistics), catalog_fills=definitions,
                       queries=chunk, checkpoint_every=64, include_statistics_output=False)
        save(folder / 'input.json', request)
        begun = time.monotonic()
        with (folder / 'probe.log').open('w') as log:
            subprocess.run([str(engine), str(folder / 'input.json'), str(folder / 'result.json')],
                env=environment, stdout=log, stderr=subprocess.STDOUT, check=True, timeout=args.timeout)
        elapsed = time.monotonic() - begun
        priced = batch_costs(chunk, read(folder / 'result.json'), fills=definitions)
        evidence = dict(batch=number, request_sha256=digest(request), engine_digest=engine_digest,
                        elapsed_seconds=elapsed, batch_jobs=len(chunk))
        for job in chunk:
            store.put(keys[job['id']], priced[job['id']], evidence)
        save(folder / 'completed.json', evidence)
        engine_seconds.append(elapsed)
        return priced

    pricing_started = time.monotonic()
    costs.update(price_batches(batches, batch, args.workers))
    pricing_seconds = time.monotonic() - pricing_started
    guard.verify(full=True)
    if any(file_hash(path) != value for path, value in input_hashes.items()):
        raise ValueError('Pricing inputs changed during estimation')
    if set(costs) != needed:
        raise ValueError('Priced jobs differ from the demand set')
    for (qid, _), job_id in plan_jobs.items():
        if costs[job_id]['wire_columns'] != costs['baseline:' + qid]['wire_columns']:
            raise ValueError('Generated plan changed output contract: ' + job_id)
    if len({c.get('cost_unit') for c in costs.values()}) != 1:
        raise ValueError('All baselines and alternatives must use the same cost unit')

    problem = copy.deepcopy(skeleton)
    problem.pop('pricing_state')
    priced_plans = unpriced = 0
    for query in problem['queries']:
        query['baseline_cost'] = costs['baseline:' + query['id']]['work']
        plans, rest = [], []
        for plan in query['plans']:
            if (query['id'], plan['id']) in plan_jobs:
                plans.append(dict(plan, cost=costs[plan_jobs[query['id'], plan['id']]]['work']))
            else:
                rest.append(plan)
        query['plans'] = plans
        if rest:
            query['unpriced_plans'] = rest
        priced_plans += len(plans)
        unpriced += len(rest)
    summary = dict(version=VERSION, demand_budget_bytes=budget, catalog_scope=args.catalog_scope,
        demanded_plans=priced_plans, unpriced_undeployable_plans=unpriced,
        priced_jobs=len(needed), baseline_jobs=len(problem['queries']),
        cache_hits=store.hits, cache_misses=store.misses, cache_writes=store.writes,
        engine_batches=len(batches), engine_seconds_total=sum(engine_seconds),
        demand_seconds=demand_seconds, pricing_wall_seconds=pricing_seconds,
        total_wall_seconds=time.monotonic() - started, workers=args.workers,
        batch_size=args.batch_size, engine_digest=engine_digest, input_sha256=input_hashes,
        implicit_rewrite_searches=0, query_executions=0, physical_builds=0,
        implementation_sha256={str(Path(__file__).resolve()): file_hash(__file__)})
    problem['cost_coverage'] = dict(complete=True,
        scope='baselines_and_plans_deployable_at_demand_budget' if budget is not None
              else 'all_supplied_baselines_and_complete_plans',
        demand_budget_bytes=budget, baseline_count=len(problem['queries']),
        priced_job_count=len(needed), priced_plan_count=priced_plans,
        unpriced_undeployable_plan_count=unpriced)
    problem.setdefault('model_provenance', {})['on_demand_pricing'] = {
        k: summary[k] for k in ('version', 'demand_budget_bytes', 'catalog_scope', 'engine_digest')}
    if budget is not None:
        _Problem(dict(problem, budget_bytes=budget))   # re-check every unpriced plan
    save(root / 'problem.json', problem)
    summary['problem_sha256'] = file_hash(root / 'problem.json')
    save(root / 'summary.json', summary)
    print(json.dumps({k: v for k, v in summary.items() if k not in ('input_sha256', 'implementation_sha256')}),
          flush=True)
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    commands = parser.add_subparsers(dest='command', required=True)
    strip = commands.add_parser('strip', help='remove all prices from an existing model')
    strip.add_argument('--problem', type=Path, required=True)
    strip.add_argument('--output', type=Path, required=True)
    build = commands.add_parser('skeleton', help='assemble an unpriced model from generation output')
    for name in ('enumeration', 'prepared', 'storage', 'output'):
        build.add_argument('--' + name, type=Path, required=True)
    build.add_argument('--resource-schema', type=Path)
    build.add_argument('--builds', type=Path)
    run = commands.add_parser('price', help='price the demand set of one budget')
    for name in ('skeleton', 'enumeration', 'prepared', 'builds', 'schema', 'statistics',
                 'engine', 'cache', 'output'):
        run.add_argument('--' + name.replace('_', '-'), dest=name, type=Path, required=True)
    run.add_argument('--materialized-statistics', type=Path)
    run.add_argument('--pricing-base-schema', type=Path)
    run.add_argument('--catalog-scope', choices=SCOPES, default='materialized')
    run.add_argument('--budget', type=int, help='demand budget in bytes; omit to price every plan')
    run.add_argument('--workers', type=int, default=4)
    run.add_argument('--batch-size', type=int, default=128)
    run.add_argument('--timeout', type=float, default=3600)
    args = parser.parse_args(argv)
    if args.command == 'strip':
        save(args.output, strip_prices(read(args.problem)))
    elif args.command == 'skeleton':
        resources = None
        if args.resource_schema is not None:
            import yaml
            resources = yaml.safe_load(args.resource_schema.read_text())
        save(args.output, skeleton_from_generation(read(args.enumeration), read(args.prepared),
             read(args.storage), resources, read(args.builds) if args.builds else None))
    else:
        if args.budget is not None and args.budget < 0:
            parser.error('Budget must be nonnegative')
        if min(args.workers, args.batch_size, args.timeout) <= 0:
            parser.error('Workers, batch size and timeout must be positive')
        price(args)


if __name__ == '__main__':
    main()
