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
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
import copy
from collections import defaultdict
import hashlib
import json
import multiprocessing
import os
from pathlib import Path
import subprocess
import time

from myscripts.index_cost_preparation import cost_job
from .generated_costs import (batch_costs, catalog_fills, file_hash,
                              materialized_view_ids, price_batches, read)
from .optimizer import _Problem
from .select import digest, save


VERSION = 'on-demand-complete-plan-pricing-v1'
ENTRY_VERSION = 'cost-entry-v1'
SCOPES = ('materialized', 'required_views', 'full')
ENVIRONMENT = {'NEUG_DISABLE_INDEX_REWRITE': '1'}
# Rough per-batch and per-request estimator seconds; only balance processes.
BATCH_SECONDS, JOB_SECONDS = 1.0, 0.035
GROUPS_PER_PROCESS = int(os.environ.get('PATHFOLD_PRICING_GROUPS_PER_PROCESS', '2'))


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

    @staticmethod
    def keyer(context):
        """key(context, .) with the context serialized once.

        canonical() sorts the keys context < job < version and separates
        without spaces, so the entry text is exactly this concatenation.
        """
        prefix = '{"context":' + canonical(context) + ',"job":'
        suffix = ',"version":' + canonical(ENTRY_VERSION) + '}'

        def key(job):
            return sha256_text(prefix + canonical({k: v for k, v in job.items() if k != 'id'}) + suffix)
        return key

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

    def __init__(self, rule, paths, enumeration, builds, root, reader=read, observed=None):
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
            # observed: the same set, computed by observed_views() in parallel.
            self.materialized = observed if observed is not None else materialized_view_ids(
                self.base_schema, reader(paths['statistics']),
                reader(paths['materialized_statistics']), self.candidates, builds)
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

    def prepare(self, all_views, pool):
        """Write the catalog schemas of many scopes in parallel, as context() would."""
        futures = {}
        for views in all_views:
            if views is None or views in self.catalogs:
                continue
            path = self.root / 'catalogs' / digest(views)[:24] / 'schema.yaml'
            futures[views] = (path, pool.submit(_write_catalog, self.base_schema,
                              [(self.candidates[v], self.builds[v]) for v in views], str(path)))
        for views, (path, future) in futures.items():
            future.result()
            statistics = (self.paths['materialized_statistics'] if set(views) <= self.materialized
                          else self.paths['statistics'])
            self.catalogs[views] = (path, statistics,
                                    catalog_fills({view: self.builds[view] for view in views}))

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


_FORKED_TASK = None


def _forked_task(item):
    return _FORKED_TASK(item)


def run_forked(function, items, processes):
    """function(item) for every item in forked workers; results in item order.

    Workers inherit the caller's state (closures included) at fork time; only
    arguments and results are pickled. The inherited heap is frozen first so
    a worker's garbage collection does not copy it page by page.
    """
    global _FORKED_TASK
    import gc
    items = list(items)
    _FORKED_TASK = function
    gc.freeze()
    try:
        with multiprocessing.get_context('fork').Pool(processes) as pool:
            return list(pool.imap(_forked_task, items, chunksize=1))
    finally:
        _FORKED_TASK = None
        gc.unfreeze()


def _load_hashed(path):
    path = Path(path).resolve()
    data = path.read_bytes()
    return str(path), hashlib.sha256(data).hexdigest(), json.loads(data)


def statistics_summary(path):
    """Worker: the parts of a statistics file that materialized_view_ids reads.

    Vertex and edge counts, and the complete property-statistics rows, with
    their original field values; materialized_view_ids is then applied to the
    summaries unchanged. Returns (resolved path, sha256, summary).
    """
    name, value_hash, stats = _load_hashed(path)
    summary = {
        'vertex_type_statistics': [{'type_name': row['type_name'], 'count': row['count']}
                                   for row in stats['vertex_type_statistics']],
        'edge_type_statistics': [{'type_name': row['type_name'], 'vertex_type_pair_statistics': [
            {'source_vertex': pair['source_vertex'], 'destination_vertex': pair['destination_vertex'],
             'count': pair['count']} for pair in row['vertex_type_pair_statistics']]}
            for row in stats['edge_type_statistics']],
        'property_statistics': {'properties': [
            {'vertex_type': row['vertex_type'], 'property': row['property'], 'complete': True}
            for row in stats.get('property_statistics', {}).get('properties', [])
            if row.get('complete') is True]}}
    return name, value_hash, summary


def demand_requests(skeleton_path, prepared_path, budget):
    """Worker: parse the skeleton and complete plans; return the demand set.

    Returns exactly what price() reads from prepared.json for this budget: the
    demanded plan jobs, their raw requests and view requirements.
    """
    hashes = {}
    name, value_hash, skeleton = _load_hashed(skeleton_path)
    hashes[name] = value_hash
    if skeleton.get('pricing_state') != 'unpriced_skeleton' or any(
            'baseline_cost' in q or q.get('unpriced_plans') or any('cost' in p for p in q['plans'])
            for q in skeleton['queries']):
        raise ValueError('Expected an unpriced skeleton (see strip/skeleton subcommands)')
    name, value_hash, prepared = _load_hashed(prepared_path)
    hashes[name] = value_hash
    if prepared.get('retained_online_version') or prepared.get('online_producer_jobs'):
        raise ValueError('On-demand pricing supports read-only complete requests only')
    if len({job['id'] for job in prepared['jobs']}) != len(prepared['jobs']):
        raise ValueError('Duplicate complete-query cost job identity')
    pending = {plan['id']: plan for plan in prepared['pending_plans']}
    records = prepared.get('job_records', {})
    demand_started = time.monotonic()
    demand = demanded_plans(skeleton, budget)
    plan_jobs = {}
    for qid, pid in demand:
        components = pending[pid]['evidence']['components']
        if len(components) != 1 or components[0].get('owner', qid) != pending[pid]['query_id']:
            raise ValueError('Expected one complete single-query job per plan: ' + pid)
        plan_jobs[qid, pid] = components[0]['job_id']
    needed = {'baseline:' + q['id'] for q in skeleton['queries']} | set(plan_jobs.values())
    demand_seconds = time.monotonic() - demand_started
    raw = {job['id']: {**job, 'wire_columns': True} for job in prepared['jobs'] if job['id'] in needed}
    requires = {job_id: records[job_id]['requires'] for job_id in needed if not job_id.startswith('baseline:')}
    return dict(hashes=hashes, skeleton=skeleton, plan_jobs=plan_jobs, needed=needed, raw=raw,
                requires=requires, demand_seconds=demand_seconds)


def _write_catalog(base_schema, pairs, path):
    """Worker: the candidate catalog of one scope, exactly as Scopes.context writes it."""
    import yaml
    from .check_automatic_rewrites import candidate_catalog
    schema = base_schema
    for candidate, build in pairs:
        schema, _ = candidate_catalog(schema, candidate, build)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(schema, sort_keys=False))


def _bind_and_key(prefix, suffix, raw_jobs):
    """Worker: cost requests of one scope and their entry keys (CostEntries.keyer)."""
    out = []
    for raw in raw_jobs:
        job = cost_job(raw)
        out.append((job, sha256_text(prefix + canonical({k: v for k, v in job.items() if k != 'id'}) + suffix)))
    return out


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
    hashes = {}
    # Wall-clock phases (reported in summary.json only).
    phases, phase_mark = {}, [time.monotonic()]

    def phase(name):
        now = time.monotonic()
        phases[name] = phases.get(name, 0.0) + now - phase_mark[0]
        phase_mark[0] = now

    def load(path):
        # Read each input once: the same bytes are hashed and parsed.
        path = Path(path).resolve()
        data = path.read_bytes()
        hashes[path] = hashlib.sha256(data).hexdigest()
        return json.loads(data)

    def hashed(path):
        # Every catalog context names the same statistics file (hundreds of MB
        # on BI); hash each file once. The inputs are re-hashed at the end.
        path = Path(path).resolve()
        if path not in hashes:
            hashes[path] = file_hash(path)
        return hashes[path]

    budget = args.budget
    # The large inputs are parsed concurrently: the complete plans (and the
    # demand set derived from them) and, for materialized scopes, the two
    # statistics files read only to find complete view observations. Workers
    # return small results and the hashes of the bytes they parsed.
    fork = multiprocessing.get_context('fork')
    summaries = {}
    with ProcessPoolExecutor(max_workers=3, mp_context=fork) as loaders:
        demand_future = loaders.submit(demand_requests, paths['skeleton'], paths['prepared'], budget)
        summary_futures = ([loaders.submit(statistics_summary, paths[key])
                            for key in ('statistics', 'materialized_statistics')]
                           if args.catalog_scope != 'full' and 'materialized_statistics' in paths else [])
        enumeration, builds = load(paths['enumeration']), load(paths['builds'])
        loaded = demand_future.result()
        summary_hashes = {}
        for future in summary_futures:
            name, value_hash, summary = future.result()
            summaries[Path(name)], summary_hashes[name] = summary, value_hash
    for name, value in {**loaded['hashes'], **summary_hashes}.items():
        if hashes.setdefault(Path(name), value) != value:
            raise ValueError('An input changed while it was being read: ' + name)
    skeleton, plan_jobs, needed = loaded['skeleton'], loaded['plan_jobs'], loaded['needed']
    records = {job_id: {'requires': required} for job_id, required in loaded['requires'].items()}
    demand_seconds = loaded['demand_seconds']
    phase('load_inputs')
    # The raw requests of exactly the demanded jobs; cost_job binds them below
    # as complete_jobs would (parameter binding is the costly part).
    queries = {q['id']: q for q in enumeration['input']['queries']}
    raw = {'baseline:' + qid: {**q, 'id': 'baseline:' + qid, 'wire_columns': True}
           for qid, q in sorted(queries.items()) if 'baseline:' + qid in needed}
    raw.update(loaded['raw'])
    if needed - set(raw):
        raise ValueError('Demanded jobs without a cost request: ' + ', '.join(sorted(needed - set(raw))[:5]))
    phase('demand_and_requests')
    # Scopes reads the two statistics files only through materialized_view_ids;
    # give it the parsed summaries of exactly those fields.
    scopes = Scopes(args.catalog_scope, paths, enumeration, builds, root,
                    reader=lambda path: summaries[Path(path).resolve()] if Path(path).resolve() in summaries
                    else load(path))
    input_hashes = {str(path): hashed(path) for path in paths.values()}
    phase('scopes_and_hashes')
    job_views = {}
    for job_id in sorted(needed):
        required = () if job_id.startswith('baseline:') else records[job_id]['requires']
        job_views[job_id] = scopes.views(required)
    contexts, jobs, keys, grouped = {}, {}, {}, defaultdict(list)
    store = CostEntries(args.cache)
    costs = {}
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        scopes.prepare(set(job_views.values()), pool)
        members = defaultdict(list)
        for job_id in sorted(needed):
            members[job_views[job_id]].append(job_id)
        futures = []
        for views, ids in members.items():
            schema, statistics, fills = scopes.context(views)
            contexts[views] = dict(engine=engine_digest, environment=ENVIRONMENT,
                schema_sha256=hashed(schema), statistics_sha256=hashed(statistics),
                catalog_fills=fills)
            prefix = '{"context":' + canonical(contexts[views]) + ',"job":'
            suffix = ',"version":' + canonical(ENTRY_VERSION) + '}'
            step = max(1, -(-len(ids) // (4 * args.workers)))
            for start in range(0, len(ids), step):
                chunk = ids[start:start + step]
                futures.append((views, chunk, pool.submit(_bind_and_key, prefix, suffix,
                                                          [raw[i] for i in chunk])))
        checked = set()
        for views, chunk, future in futures:
            for job_id, (job, key) in zip(chunk, future.result()):
                jobs[job_id], keys[job_id] = job, key
                if views not in checked:
                    checked.add(views)
                    if key != CostEntries.key(contexts[views], job):
                        raise AssertionError('Fast cost-entry key differs from the canonical key')
    phase('catalogs_bind_and_keys')
    for job_id in sorted(needed):
        cached = store.get(keys[job_id])
        if cached is None:
            grouped[job_views[job_id]].append(jobs[job_id])
        else:
            costs[job_id] = cached
    batches = [(views, scope[start:start + args.batch_size])
               for views, scope in grouped.items() for start in range(0, len(scope), args.batch_size)]
    engine_seconds = []

    def build_request(number, scoped_batch):
        views, chunk = scoped_batch
        folder = root / 'batches' / f'{number:04d}'
        schema, statistics, definitions = scopes.context(views)
        request = dict(schema=str(schema), stats_path=str(statistics), catalog_fills=definitions,
                       queries=chunk, checkpoint_every=64, include_statistics_output=False)
        return folder, request, chunk, definitions, str(statistics)

    def write_batch(number, scoped_batch):
        folder, request, chunk, definitions, statistics = build_request(number, scoped_batch)
        # Machine-read request: compact JSON uses the C encoder (same content).
        folder.mkdir(parents=True, exist_ok=True)
        (folder / 'input.json').write_text(json.dumps(request, ensure_ascii=False) + '\n')
        return folder, request, chunk, definitions, statistics

    def finish_batch(number, folder, request, chunk, definitions, **timing):
        priced = batch_costs(chunk, read(folder / 'result.json'), fills=definitions)
        evidence = dict(batch=number, request_sha256=digest(request), engine_digest=engine_digest,
                        batch_jobs=len(chunk), **timing)
        for job in chunk:
            store.put(keys[job['id']], priced[job['id']], evidence)
        save(folder / 'completed.json', evidence)
        return priced

    def batch(number, scoped_batch):
        folder, request, chunk, definitions, _ = write_batch(number, scoped_batch)
        begun = time.monotonic()
        with (folder / 'probe.log').open('w') as log:
            subprocess.run([str(engine), str(folder / 'input.json'), str(folder / 'result.json')],
                env=environment, stdout=log, stderr=subprocess.STDOUT, check=True, timeout=args.timeout)
        elapsed = time.monotonic() - begun
        engine_seconds.append(elapsed)
        return finish_batch(number, folder, request, chunk, definitions, elapsed_seconds=elapsed)

    phase('cache_lookup')
    pricing_started = time.monotonic()
    processes = 0
    mode = getattr(args, 'process_batches', 'queue')
    if batches and mode == 'queue':
        # Dynamic scheduling (estimate_index_queries --queue): every estimator
        # process starts once and keeps claiming the next batch ticket until
        # none is left, so per-request cost differences cannot leave one
        # process with the slowest batches. Each batch is still planned in a
        # fresh catalog and statistics manager. Tickets are ordered by
        # statistics file, then heaviest first, so a process switches its one
        # parsed statistics text at most once.
        processes = min(args.workers, len(batches))
        numbers = list(range(len(batches)))
        slices = [numbers[i::processes] for i in range(processes)]

        def write_slice(part):
            for n in part:
                write_batch(n, batches[n])
            return len(part)

        run_forked(write_slice, slices, processes)
        statistics_of = [str(scopes.context(views)[1]) for views, _ in batches]
        work = [BATCH_SECONDS + JOB_SECONDS * len(chunk) for _, chunk in batches]
        statistics_work = defaultdict(float)
        for n in numbers:
            statistics_work[statistics_of[n]] += work[n]
        ordered = sorted(statistics_work, key=lambda name: (-statistics_work[name], name))
        # One queue per statistics file, heaviest batch first. Processes start
        # on the queues in proportion to their work and then drain the others,
        # so few processes ever parse a second statistics text.
        queues = [root / 'queue' / f'{rank:02d}' for rank in range(len(ordered))]
        for rank, name in enumerate(ordered):
            queues[rank].mkdir(parents=True, exist_ok=True)
            members = sorted((n for n in numbers if statistics_of[n] == name), key=lambda n: (-work[n], n))
            for position, n in enumerate(members):
                folder = root / 'batches' / f'{n:04d}'
                (queues[rank] / f'{position:06d}.ticket').write_text(
                    json.dumps([str(folder / 'input.json'), str(folder / 'result.json')]))
        total_work = sum(statistics_work.values())
        starts = [max(1, round(processes * statistics_work[name] / total_work)) for name in ordered]
        starts[0] += processes - sum(starts)
        first = [rank for rank, count in enumerate(starts) for _ in range(max(count, 0))][:processes]
        first += [0] * (processes - len(first))

        def run_engine(index):
            folder = root / 'processes' / f'{index:03d}'
            folder.mkdir(parents=True, exist_ok=True)
            plan = [first[index]] + [rank for rank in range(len(queues)) if rank != first[index]]
            begun = time.monotonic()
            with (folder / 'probe.log').open('w') as log:
                completed = subprocess.run([str(engine), '--queue', ','.join(str(queues[r]) for r in plan)],
                                           env=environment, stdout=log, stderr=subprocess.STDOUT,
                                           timeout=args.timeout)
            return completed.returncode, time.monotonic() - begun

        with ThreadPoolExecutor(max_workers=processes) as threads:
            outcomes = list(threads.map(run_engine, range(processes)))
        for index, (status, elapsed) in enumerate(outcomes):
            engine_seconds.append(elapsed)
            if status != 0:
                raise subprocess.CalledProcessError(status, [str(engine), '--queue', str(root / 'queue')],
                    output='see ' + str(root / 'processes' / f'{index:03d}' / 'probe.log'))
        if any((root / 'queue').glob('*/*.ticket')):
            raise ValueError('Estimator processes left unclaimed batch tickets')

        def finish_slice(part):
            before, priced = store.writes, {}
            for n in part:
                folder, request, chunk, definitions, _ = build_request(n, batches[n])
                priced.update(finish_batch(n, folder, request, chunk, definitions,
                                           scheduling='queue', queue_processes=processes))
            return priced, store.writes - before

        for priced, writes in run_forked(finish_slice, slices, processes):
            costs.update(priced)
            store.writes += writes
    elif batches and mode == 'many':
        # One estimator process runs several batches (estimate_index_queries
        # --many): each batch is still planned in a fresh catalog and
        # statistics manager, exactly as in its own process, but the
        # statistics text is read and parsed once per process instead of once
        # per batch. Batches go to processes longest-first; within a process
        # they are ordered by statistics file so its single parse stays valid.
        processes = min(args.workers, len(batches))
        # Per-request planning cost varies widely between queries, so a static
        # split by request count leaves stragglers. Make GROUPS_PER_PROCESS
        # groups per process (longest-first) and let free workers take the
        # next group, heaviest first. Each group is one estimator process.
        groups = min(len(batches), processes * GROUPS_PER_PROCESS)
        load, members = [0.0] * groups, [[] for _ in range(groups)]
        work = [BATCH_SECONDS + JOB_SECONDS * len(chunk) for _, chunk in batches]
        for number in sorted(range(len(batches)), key=lambda n: (-work[n], n)):
            group = min(range(groups), key=lambda g: (load[g], g))
            members[group].append(number)
            load[group] += work[number]
        order = sorted(range(groups), key=lambda g: (-load[g], g))
        statistics_of = [str(scopes.context(views)[1]) for views, _ in batches]

        def run_group(group):
            # Runs in a forked worker: write this group's requests, estimate
            # them in one process, parse the results and store the entries.
            numbers = sorted(members[group], key=lambda n: (statistics_of[n], n))
            written = {n: write_batch(n, batches[n]) for n in numbers}
            folder = root / 'processes' / f'{group:03d}'
            folder.mkdir(parents=True, exist_ok=True)
            listing = [[str(written[n][0] / 'input.json'), str(written[n][0] / 'result.json')] for n in numbers]
            save(folder / 'batches.json', listing)
            begun = time.monotonic()
            with (folder / 'probe.log').open('w') as log:
                subprocess.run([str(engine), '--many', str(folder / 'batches.json')], env=environment,
                               stdout=log, stderr=subprocess.STDOUT, check=True, timeout=args.timeout)
            elapsed = time.monotonic() - begun
            writes_before = store.writes
            priced = {}
            for n in numbers:
                folder_n, request, chunk, definitions, _ = written[n]
                priced.update(finish_batch(n, folder_n, request, chunk, definitions,
                                           process=group, process_elapsed_seconds=elapsed,
                                           process_batches=len(numbers)))
            return priced, elapsed, store.writes - writes_before

        for priced, elapsed, writes in run_forked(run_group, order, processes):
            costs.update(priced)
            engine_seconds.append(elapsed)
            store.writes += writes
    else:
        costs.update(price_batches(batches, batch, args.workers))
    pricing_seconds = time.monotonic() - pricing_started
    phase('engine_pricing')
    guard.verify(full=True)
    with ThreadPoolExecutor(max_workers=max(1, len(input_hashes))) as threads:
        rehashed = list(threads.map(file_hash, input_hashes))
    if rehashed != list(input_hashes.values()):
        raise ValueError('Pricing inputs changed during estimation')
    phase('verify_engine_and_inputs')
    if set(costs) != needed:
        raise ValueError('Priced jobs differ from the demand set')
    for (qid, _), job_id in plan_jobs.items():
        if costs[job_id]['wire_columns'] != costs['baseline:' + qid]['wire_columns']:
            raise ValueError('Generated plan changed output contract: ' + job_id)
    if len({c.get('cost_unit') for c in costs.values()}) != 1:
        raise ValueError('All baselines and alternatives must use the same cost unit')

    problem = skeleton   # the parsed skeleton is not used again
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
        engine_batches=len(batches), engine_processes=processes or len(batches),
        engine_seconds_total=sum(engine_seconds),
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
    phase('assemble_problem')
    if budget is not None:
        _Problem(dict(problem, budget_bytes=budget))   # re-check every unpriced plan
    phase('recheck_problem')
    save(root / 'problem.json', problem)
    summary['problem_sha256'] = file_hash(root / 'problem.json')
    phase('save_problem')
    summary['phase_seconds'] = phases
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
    run.add_argument('--process-batches', choices=('queue', 'many', 'single'), default='queue',
                     help='queue: estimator processes claim batches dynamically (needs --queue); '
                          'many: static groups per process (needs --many); single: one process per batch')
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
