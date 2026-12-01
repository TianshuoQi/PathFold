"""In-memory index enumeration, rewrite generation, pricing and Greedy selection.

usage: inmem_pipeline.py <bi|lsqb> <output-dir> <budget_mb,...> [workers]

Each budget is priced cold and separately: only the C(A) it can deploy.

One process holds every intermediate result as Python objects. Nothing is
written between stages except the request/response files the C++ engine
needs, which live on /dev/shm and are removed at the end; the enumerator's
result is streamed through a pipe. The output directory receives only the
selected indexes (one .cypher file of build commands each) and a summary.

Generation imports the dataset's generation tree (BI: gen-code, LSQB: the v17
generator port). Pricing and Greedy then switch, in the same process, to the
main tree's modules; the data passed between them are plain dicts and lists.
"""
import argparse
import copy
import gc
import json
import os
import shutil
import subprocess
import sys
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

SCRIPT_ROOT = Path(__file__).resolve().parents[1]
parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
parser.add_argument('kind', choices=('bi', 'lsqb'))
parser.add_argument('output', type=Path)
parser.add_argument('budgets', help='Comma-separated budgets in decimal MB')
parser.add_argument('workers', type=int, nargs='?', default=32)
parser.add_argument('--engine', type=Path, default=os.getenv('INMEM_ENGINE'))
parser.add_argument('--bi-input', type=Path, default=os.getenv('INMEM_BI_INPUT'))
parser.add_argument('--lsqb-source', type=Path, default=os.getenv('INMEM_LSQB_SOURCE'))
args = parser.parse_args()
if args.engine is None:
    parser.error('set --engine or INMEM_ENGINE to the native helper directory')
if args.kind == 'bi' and args.bi_input is None:
    parser.error('set --bi-input or INMEM_BI_INPUT to the prepared BI inputs')
if args.kind == 'lsqb' and args.lsqb_source is None:
    parser.error('set --lsqb-source or INMEM_LSQB_SOURCE to the prepared LSQB inputs')
ENGINE = args.engine.resolve()
MAIN_TREE = str(SCRIPT_ROOT)
TREES = {kind: str(Path(os.getenv(f'INMEM_{kind.upper()}_GENERATOR',
                                   SCRIPT_ROOT / 'generators' / kind)).resolve())
         for kind in ('bi', 'lsqb')}
BI_INPUT = args.bi_input
LSQB_SOURCE = args.lsqb_source
BI_HISTORY = SCRIPT_ROOT.parent / 'inputs/bi-history'
METADATA_RESERVE_BYTES = 16384

kind, output = args.kind, args.output.resolve()
budgets = [int(value) * 1_000_000 for value in args.budgets.split(',')]
workers = args.workers
if output.exists():
    raise SystemExit('Use a fresh output directory')
work = Path('/dev/shm') / f'inmem-{kind}-{os.getpid()}'
work.mkdir()
os.environ.update(LD_LIBRARY_PATH=str(ENGINE), NEUG_DISABLE_INDEX_REWRITE='1', NEUG_INDEX_ENDPOINT_KEYS_ONLY='1')
os.environ.pop('NEUG_INDEX_REWRITE_ALLOW_TARGETS', None)
sys.path.insert(0, MAIN_TREE)
sys.path.insert(0, TREES[kind])

timing = {}
mark = [time.monotonic()]
started = mark[0]


def phase(name):
    now = time.monotonic()
    timing[name] = timing.get(name, 0.0) + now - mark[0]
    mark[0] = now


def read(path):
    return json.loads(Path(path).read_text())


def write(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False))


def engine(name, request, folder, *, extra_env=None, args=None):
    """One engine process; request and response live on /dev/shm."""
    folder = work / folder
    folder.mkdir(parents=True, exist_ok=True)
    write(folder / 'input.json', request)
    env = {**os.environ, **(extra_env or {})}
    command = [str(ENGINE / name)] + (args(folder) if args else [str(folder / 'input.json'), str(folder / 'result.json')])
    completed = subprocess.run(command, env=env, capture_output=True, timeout=3600)
    if completed.returncode != 0:
        raise RuntimeError(f'{name} failed: ' + completed.stderr.decode()[-2000:])
    return read(folder / 'result.json')


def enumerate_in_memory(job):
    """Run the enumerator and parse its compact result straight from the pipe."""
    write(work / 'job.json', job)
    completed = subprocess.run([str(ENGINE / 'enumerate_bi_history'), str(work / 'job.json'), '/dev/stdout'],
                               env={**os.environ, 'NEUG_ENUMERATION_COMPACT': '1'}, capture_output=True, timeout=3600)
    if completed.returncode != 0:
        raise RuntimeError('enumerator failed: ' + completed.stderr.decode()[-2000:])
    return json.loads(completed.stdout), completed.stderr.decode().strip()


class SharedStatistics:
    """Parse the source statistics once; later json.loads of the same text reuse it.

    Every consumer only reads the statistics (as Experiment.prepare_statistics
    already shares one parsed object across the file-based pipeline).
    """

    def __init__(self, path):
        self.text = Path(path).read_text()
        self.value = json.loads(self.text)
        self._loads = json.loads

    def __enter__(self):
        original, text, value = self._loads, self.text, self.value

        def loads(s, *args, **kwargs):
            if isinstance(s, str) and len(s) == len(text) and s == text:
                return value
            return original(s, *args, **kwargs)
        json.loads = loads
        return self

    def __exit__(self, *exc):
        json.loads = self._loads


class _NoCopy:
    """copy-module stand-in: deepcopy returns its argument. Used only where the
    copied input is never read again, so the copy is pure overhead."""
    @staticmethod
    def deepcopy(value, memo=None):
        return value


def without_copies(function, module):
    def call(*args, **kwargs):
        original = module.copy
        module.copy = _NoCopy
        try:
            return function(*args, **kwargs)
        finally:
            module.copy = original
    return call


def baseline_records_from(request, result, job):
    """read_baseline_binding without its file manifest: original wire columns only."""
    import hashlib
    if result.get('executes_queries') is not False:
        raise ValueError('Baseline columns require a metadata-only planning result')
    inputs = {row['id']: row for row in request['queries']}
    outputs = {row['id']: row for row in result['queries']}
    plans = {}
    for query in job['queries']:
        identifier = 'baseline:' + query['id']
        original, row = inputs.get(identifier), outputs.get(identifier)
        if original is None or row is None or row.get('ok') is not True or 'wire_columns' not in row:
            continue
        if row.get('wire_column_source') != 'GResultSchema_alias_contract' or not row['wire_columns']:
            raise ValueError('Baseline wire columns lack the execution alias contract: ' + identifier)
        plans[identifier] = {'id': identifier, 'ok': True, 'columns': row['wire_columns'],
                             'logical_columns': row.get('columns'), 'column_namespace': 'wire',
                             'wire_column_source': row['wire_column_source'], 'cypher': query['cypher'],
                             'parameter_types': query.get('parameter_types', {}),
                             'query_sha256': hashlib.sha256(query['cypher'].encode()).hexdigest()}
    evidence = {'column_namespace': 'wire', 'wire_column_source': 'GResultSchema_alias_contract',
                'executes_queries': False, 'transport': 'in_memory'}
    return plans, evidence


def core_generation(enumeration, schema, estimates, budget_bytes, limits, baseline_records, binding_evidence,
                    *, admitted_already=False):
    """generate_rewrites.generate without reading or writing artifacts.

    admitted_already: the pool was admitted at this same budget (BI capability
    gate); admitting a subset of an admitted pool again changes nothing."""
    from myscripts.enumerate_bi_history import validate_candidate_parameter_independence
    from myscripts.index_native_materialization import native_realizations
    from myscripts.index_cross_query_count_reuse import augment_count_reuse
    from myscripts.estimate_joint_index_plans import prepare_joint_jobs
    import selection.budget as budget_module
    validate_candidate_parameter_independence(enumeration)
    if admitted_already:
        admitted = enumeration
    else:
        admitted, _ = without_copies(budget_module.admit, budget_module)(enumeration, estimates, budget_bytes)
    primary = {n['type_name']: n['primary_keys'][0] for n in schema['schema']['vertex_types']
               if len(n.get('primary_keys', [])) == 1}
    gc.freeze()
    native, accesses, builds, rejected = native_realizations(admitted, primary)
    native = augment_count_reuse(native, builds, schema=schema, max_states=limits['max_combinations'],
                                 max_added_usages=limits['max_plans'], max_physical_views=limits['max_views'])
    candidates = {c['id']: c for c in native['candidates']}
    prepared = prepare_joint_jobs(native, candidates, accesses, max_views=limits['max_views'],
                                  max_plans=limits['max_plans'], max_combinations=limits['max_combinations'],
                                  baseline_plans=baseline_records)
    gc.unfreeze()
    available = {key.removeprefix('baseline:') for key in baseline_records}
    missing = sorted({q['id'] for q in admitted['input']['queries']} - available)
    prepared['baseline_plans'] = baseline_records
    prepared['baseline_binding_evidence'] = binding_evidence
    prepared['output_contract'] = {'status': 'available' if not missing else 'pending_baseline_wire_metadata',
                                   'column_namespace': 'wire', 'missing_query_ids': missing}
    if missing:
        raise ValueError('Missing original output contracts: ' + ', '.join(missing))
    return admitted, native, builds, prepared


def pricing_catalog(build, admitted, schema, statistics, estimates, native):
    """Fork a child that builds the final hypothetical catalog and writes the
    schema/statistics the estimator reads; returns a join function."""
    import yaml
    (work / 'pricing').mkdir(exist_ok=True)
    pid = os.fork()
    if pid == 0:
        status = 1
        try:
            final = build(admitted, schema, statistics, estimates)
            if not final['failures'] and final['enumeration']['candidates'] == native['candidates']:
                (work / 'pricing/schema.yaml').write_text(yaml.safe_dump(final['schema'], sort_keys=False))
                write(work / 'pricing/statistics.json', final['statistics'])
                status = 0
        finally:
            os._exit(status)

    def join():
        _, code = os.waitpid(pid, 0)
        if code != 0:
            raise ValueError('Final hypothetical catalog disagrees with the generated definitions')
    return join


def generate_bi():
    import yaml
    from myscripts.enumerate_bi_history import annotate_workload, prepare, validate_candidate_parameter_independence
    from myscripts.index_candidate_refinements import assign_candidate_ids, refine_candidates
    from myscripts.index_native_materialization import physical_source_enumeration
    from myscripts.index_native_cost_catalog import hypothetical_native_catalog
    from myscripts.estimate_joint_index_plans import map_queries
    from selection.budget import admit, estimate_candidates, POLICY as STORAGE_POLICY
    from selection import generated_costs
    from selection.regenerate_candidate_inputs import add_metadata_reserve, RESERVE_POLICY
    from selection.native_capabilities import registration_input, registration_decisions, eligible_enumeration
    from selection.complete_plan_admission import admit_complete_plan_candidates
    from selection.ldbc_generated_experiment import (canonical_job, augmented_schema, label_capacity_evidence,
                                                     literal_workload, require_existing_carrier_domain)
    # INMEM_BI_HISTORY: another literal history over the same SF1 source (e.g. 1024 queries).
    history = Path(os.environ.get('INMEM_BI_HISTORY', str(BI_HISTORY)))
    statistics_path = BI_INPUT / 'source-statistics/statistics.json'
    source_schema = BI_INPUT / 'source-statistics/schema.yaml'
    workload = read(history / 'workload.json')
    literal_workload(workload)
    config = read(BI_INPUT / 'config.json')
    require_existing_carrier_domain(config)
    stats = SharedStatistics(statistics_path)
    with stats:
        capacity, _ = label_capacity_evidence(BI_INPUT / 'source-capacity/evidence.json', source_schema,
                                              statistics_path)
    config['schema'] = str(source_schema)
    write(work / 'config.json', config)
    job = canonical_job(prepare(history / 'history.json', history / 'manifest.json', work / 'config.json',
                                compact_history=True, specialize_parameters=False), workload)
    schema, _ = augmented_schema(job, yaml.safe_load(source_schema.read_text()))
    schema['native_label_capacity'] = copy.deepcopy(capacity)
    schema_path = work / 'schema.yaml'
    schema_path.write_text(yaml.safe_dump(schema, sort_keys=False))
    phase('prepare_inputs')

    request = dict(schema=str(schema_path), stats_path=str(statistics_path),
                   queries=[dict(id='baseline:' + q['id'], cypher=q['cypher'], parameter_types={}, wire_columns=True)
                            for q in job['queries']], checkpoint_every=64, include_statistics_output=False)
    raw = engine('estimate_index_queries', request, 'baseline')
    if raw.get('complete') is not True or any(q.get('ok') is not True for q in raw.get('queries', [])):
        raise ValueError('Original query binding failed')
    baseline_records, binding_evidence = baseline_records_from(request, raw, job)
    phase('baseline_binding')

    enumeration, log = enumerate_in_memory(job)
    phase('index_enumeration_engine')
    enumeration['input'] = copy.deepcopy(job)
    assign_candidate_ids(enumeration)
    annotate_workload(enumeration)
    validate_candidate_parameter_independence(enumeration)
    ids = {c['definition_key']: c['id'] for c in enumeration['candidates']}
    for row in enumeration.get('candidate_workload', []):
        row['candidate_id'] = ids[row['definition_key']]
    phase('index_annotation')

    with stats:
        estimates = estimate_candidates(enumeration, schema_path, statistics_path,
                                        ENGINE / 'estimate_index_queries', work / 'storage', timeout=3600)
    estimates = add_metadata_reserve(estimates, METADATA_RESERVE_BYTES)
    phase('storage_estimation')

    # Native capability gate, as Experiment.capability_pool.
    import selection.budget as budget_module
    import selection.native_capabilities as capability_module
    admitted, _ = without_copies(budget_module.admit, budget_module)(enumeration, estimates, max(budgets_all))
    catalog = hypothetical_native_catalog(admitted, schema, stats.value, estimates)
    if catalog['failures']:
        raise ValueError('Physical rendering failed before the native capability audit')
    (work / 'capability').mkdir()
    (work / 'capability/schema.yaml').write_text(yaml.safe_dump(catalog['schema'], sort_keys=False))
    registration = registration_input(catalog['builds'])
    result = engine('check_index_rewrites', registration, 'capability', extra_env={'NEUG_DISABLE_INDEX_REWRITE': '0'},
                    args=lambda f: ['--compile-only', '--schema', str(f / 'schema.yaml'), '--input',
                                    str(f / 'input.json'), '--output', str(f / 'result.json')])
    failures, audit = registration_decisions(registration, result)
    eligible, _ = without_copies(eligible_enumeration, capability_module)(admitted, catalog['enumeration'],
                                                                         failures, audit)
    phase('native_capability')

    limits = dict(max_views=job['limits']['views'], max_plans=job['limits']['max_generated'],
                  max_combinations=job['limits']['max_combinations'])
    admitted, native, builds, prepared = core_generation(eligible, schema, estimates, max(budgets_all), limits,
                                                         baseline_records, binding_evidence, admitted_already=True)
    phase('rewrite_generation')

    join_catalog = pricing_catalog(hypothetical_native_catalog, admitted, schema, stats.value, estimates, native)
    storage = {c['id']: dict(unit='bytes', value=estimates[c['enumerated_candidate_id']]['estimated_bytes'],
                             evidence='estimated', is_proven_bound=False,
                             provenance=STORAGE_POLICY + '+' + RESERVE_POLICY) for c in native['candidates']}
    selection_enumeration, selection_storage, _ = admit_complete_plan_candidates(
        native, prepared, dict(storage=storage, catalog_kind='hypothetical'))
    join_catalog()
    phase('catalog_and_plan_admission')
    return dict(enumeration=selection_enumeration, storage=selection_storage.get('storage', selection_storage),
                prepared=prepared, builds=builds, resource_schema=schema,
                counts=dict(enumerated=len(ids), native=len(native['candidates']),
                            selectable=len(selection_enumeration['candidates']),
                            plans=len(prepared['pending_plans'])), enumerator_log=log)


def generate_lsqb():
    import yaml
    from myscripts.enumerate_bi_history import annotate_workload, validate_candidate_parameter_independence
    from myscripts.index_candidate_refinements import assign_candidate_ids
    from myscripts.index_native_cost_catalog import hypothetical_native_catalog
    from selection.budget import estimate_candidates, POLICY as STORAGE_POLICY
    from selection.generate_rewrites import read_baseline_binding
    from selection.regenerate_candidate_inputs import add_metadata_reserve, source_job, RESERVE_POLICY
    source = LSQB_SOURCE
    job = source_job(source)
    if job.get('scope') not in (None, 'all'):
        raise ValueError('Unsupported archived scope')
    schema_path, statistics_path = source / 'prepare/schema.yaml', source / 'prepare/statistics.json'
    job['schema'] = str(schema_path)
    schema = yaml.safe_load(schema_path.read_text())
    stats = SharedStatistics(statistics_path)
    prepared_limits = read(source / 'plans/prepared.json')['limits']
    baseline_records, binding_evidence = read_baseline_binding(source / 'prepare/baseline-binding.json',
                                                               {'input': job}, schema_path)
    phase('prepare_inputs')

    enumeration, log = enumerate_in_memory(job)
    phase('index_enumeration_engine')
    enumeration['input'] = job
    assign_candidate_ids(enumeration)
    annotate_workload(enumeration)
    validate_candidate_parameter_independence(enumeration)
    ids = {c['definition_key']: c['id'] for c in enumeration['candidates']}
    for row in enumeration.get('candidate_workload', []):
        row['candidate_id'] = ids[row['definition_key']]
    phase('index_annotation')

    with stats:
        estimates = estimate_candidates(enumeration, schema_path, statistics_path,
                                        ENGINE / 'estimate_index_queries', work / 'storage', timeout=3600)
    estimates = add_metadata_reserve(estimates, METADATA_RESERVE_BYTES)
    phase('storage_estimation')

    admitted, native, builds, prepared = core_generation(enumeration, schema, estimates, 128_000_000,
                                                         prepared_limits, baseline_records, binding_evidence)
    phase('rewrite_generation')

    join_catalog = pricing_catalog(hypothetical_native_catalog, admitted, schema, stats.value, estimates, native)
    storage = {c['id']: dict(value=estimates[c['enumerated_candidate_id']]['estimated_bytes'], unit='bytes',
                             evidence='estimated', provenance=STORAGE_POLICY + '+' + RESERVE_POLICY,
                             is_proven_bound=False) for c in native['candidates']}
    join_catalog()
    phase('catalog_and_plan_admission')
    return dict(enumeration=native, storage=storage, prepared=prepared, builds=builds,
                resource_schema=None,
                counts=dict(enumerated=len(ids), native=len(native['candidates']),
                            selectable=len(native['candidates']), plans=len(prepared['pending_plans'])),
                enumerator_log=log)


def switch_to_main_tree():
    for name in list(sys.modules):
        if name.split('.')[0] in ('selection', 'myscripts'):
            del sys.modules[name]
    sys.path.remove(TREES[kind])


PER_VIEW = os.environ.get('INMEM_PRICING', 'full') == 'perview'
import re as _re
VIEW_DIGEST = _re.compile(r'(?:iv|IVF)_([0-9a-f]{16})-native')


class ViewCatalog:
    """The full pricing catalog split into its original part and per-view parts.

    schema_json(views) is the catalog schema restricted to the original types
    and properties plus those of `views`, every element in its catalog order
    (type IDs unchanged). fills(views) are those views' FILL definitions, in
    catalog order."""

    def __init__(self, schema_path, fills):
        import yaml
        loader = getattr(yaml, 'CSafeLoader', yaml.SafeLoader)
        self.document = yaml.load(Path(schema_path).read_text(), Loader=loader)
        inner = self.document['schema']
        self.vertex = []
        for row in inner['vertex_types']:
            properties = [(VIEW_DIGEST.findall(p['property_name']), p) for p in row.get('properties', [])]
            self.vertex.append((row, properties))
        self.edges = [(VIEW_DIGEST.findall(row['type_name']), row) for row in inner['edge_types']]
        self.fill_list = [(set(VIEW_DIGEST.findall(f.split('FROM')[0])), f) for f in fills]

    @staticmethod
    def kept(found, views):
        return not found or set(found) <= views

    def schema_json(self, views):
        vertex_types = []
        for row, properties in self.vertex:
            copy_row = dict(row)
            if 'properties' in row:
                copy_row['properties'] = [p for found, p in properties if self.kept(found, views)]
            vertex_types.append(copy_row)
        edge_types = [row for found, row in self.edges if self.kept(found, views)]
        document = dict(self.document, schema=dict(self.document['schema'], vertex_types=vertex_types,
                                                   edge_types=edge_types))
        import yaml
        dumper = getattr(yaml, 'CSafeDumper', yaml.SafeDumper)
        return yaml.dump(document, Dumper=dumper, sort_keys=False)

    def fills(self, views):
        return [f for found, f in self.fill_list if found <= views]


def price_and_select(generated):
    import yaml
    from myscripts.index_cost_preparation import cost_job
    from selection.generated_costs import batch_costs, catalog_fills
    from selection.lazy_pricing import demanded_plans, run_forked
    from selection.estimate import priced_problem, supplied_cost_job_ids
    from selection.optimizer import optimize
    import random
    import re
    import threading
    enumeration, prepared, builds = generated['enumeration'], generated['prepared'], generated['builds']
    # lazy_pricing.skeleton_from_generation without its defensive deep copy:
    # the placeholder-priced structure is shared by every budget and never
    # mutated below; each budget assembles its own priced copy.
    queries_by_id = {q['id']: q for q in enumeration['input']['queries']}
    placeholder = {job: dict(work=0, cost_unit='estimated_execution_work')
                   for job in supplied_cost_job_ids(queries_by_id, prepared)}
    # plan_fingerprint hashes the JSON of the whole prepared model; it is
    # provenance for a model written to disk and is read by no selector.
    import selection.estimate as estimate_module
    original_fingerprint = estimate_module.fingerprint
    estimate_module.fingerprint = lambda value: 'not_computed_in_memory'
    try:
        skeleton = without_copies(priced_problem, estimate_module)(
            enumeration, dict(prepared, missing_baselines={}), generated['storage'], placeholder,
            provenance=dict(version='in-memory-on-demand', structure_only=True))
    finally:
        estimate_module.fingerprint = original_fingerprint
    if generated['resource_schema'] is not None:
        from selection.native_resources import apply_native_resources
        skeleton = apply_native_resources(skeleton, generated['resource_schema'], builds)
    for query in skeleton['queries']:
        query.pop('baseline_cost', None)
        query['plans'] = [{k: v for k, v in plan.items() if k != 'cost'}
                          for plan in [*query.get('plans', []), *query.pop('unpriced_plans', [])]]
    skeleton.pop('pricing_state', None)
    pending_plans = {plan['id']: plan for plan in prepared['pending_plans']}
    queries = {q['id']: q for q in enumeration['input']['queries']}
    prepared_jobs = {job['id']: job for job in prepared['jobs']}
    schema_path, statistics_path = work / 'pricing/schema.yaml', work / 'pricing/statistics.json'
    fills = catalog_fills(builds)
    view_catalog = ViewCatalog(schema_path, fills) if PER_VIEW else None
    phase('model_skeleton')

    def weight(job):
        # Planning cost grows with the cycles of the pattern: order heavy jobs
        # first so the light ones fill the tail of the dynamic queue.
        match = job['cypher'].split('RETURN')[0]
        nodes = len(set(re.findall(r'\(`([^`]+)`', match)))
        edges = len(re.findall(r'\]-', match))
        return (edges - nodes + 1, edges)

    def price(budget):
        """Cold pricing of exactly the C(A) this budget can deploy."""
        tag = f'{budget // 1_000_000}MB'
        demand = demanded_plans(skeleton, budget)
        plan_jobs = {}
        for qid, pid in demand:
            components = pending_plans[pid]['evidence']['components']
            if len(components) != 1:
                raise ValueError('Expected one complete job per plan: ' + pid)
            plan_jobs[qid, pid] = components[0]['job_id']
        needed = {'baseline:' + q['id'] for q in skeleton['queries']} | set(plan_jobs.values())
        raw = {'baseline:' + qid: {**q, 'id': 'baseline:' + qid, 'wire_columns': True}
               for qid, q in queries.items() if 'baseline:' + qid in needed}
        raw.update({i: {**prepared_jobs[i], 'wire_columns': True} for i in needed if i in prepared_jobs})
        phase(tag + ':pricing_demand')

        ids = sorted(needed)
        step = max(1, -(-len(ids) // (4 * workers)))
        chunks = [ids[i:i + step] for i in range(0, len(ids), step)]
        jobs = {}
        for chunk, bound in zip(chunks, run_forked(lambda chunk: [cost_job(raw[i]) for i in chunk], chunks, workers)):
            jobs.update(zip(chunk, bound))
        phase(tag + ':pricing_bind')

        size = int(os.environ.get('INMEM_BATCH', '0')) or min(64, max(4, round(len(ids) / (workers * 16))))
        folder_root = work / 'pricing' / tag
        queue = folder_root / 'queue'
        queue.mkdir(parents=True)
        if PER_VIEW:
            # Each job is planned in a catalog holding only the views it reads
            # (the plan's own A): the original schema plus those views'
            # columns, derived tables and FILL definitions, in catalog order.
            groups = defaultdict(list)
            for i in ids:
                groups[frozenset(VIEW_DIGEST.findall(jobs[i]['cypher']))].append(i)
            requests = []
            for views, members in groups.items():
                members.sort(key=lambda i: (weight(jobs[i]), i), reverse=True)
                # Jobs per request: a request's jobs share one small catalog;
                # fewer jobs per request balance heavy queries across workers.
                chunk = int(os.environ.get('INMEM_PERVIEW_CHUNK', '64'))
                for start in range(0, len(members), chunk):
                    requests.append((views, members[start:start + chunk]))
            requests.sort(key=lambda item: (max(weight(jobs[i]) for i in item[1]), len(item[1]),
                                            sorted(item[0])), reverse=True)
            batches = [[jobs[i] for i in members] for _, members in requests]
            batch_fills = [view_catalog.fills(views) for views, _ in requests]

            def write_requests(span):
                for n in span:
                    folder = folder_root / 'batches' / f'{n:05d}'
                    folder.mkdir(parents=True)
                    schema_file = folder / 'schema.yaml'
                    schema_file.write_text(view_catalog.schema_json(requests[n][0]))
                    (folder / 'input.json').write_text(json.dumps(dict(
                        schema=str(schema_file), stats_path=str(statistics_path),
                        catalog_fills=batch_fills[n], queries=batches[n], checkpoint_every=64,
                        include_statistics_output=False)))
                    (queue / f'{n:06d}.ticket').write_text(
                        json.dumps([str(folder / 'input.json'), str(folder / 'result.json')]))
                return len(span)
            spans = [range(k, len(batches), workers) for k in range(min(workers, len(batches)))]
            run_forked(write_requests, spans, workers)
        else:
            spread = list(ids)
            random.Random(0).shuffle(spread)
            spread.sort(key=lambda i: weight(jobs[i]), reverse=True)
            batches = [[jobs[i] for i in spread[start:start + size]] for start in range(0, len(spread), size)]
            batch_fills = [fills] * len(batches)
            for n in range(len(batches)):   # already heaviest first
                folder = folder_root / 'batches' / f'{n:05d}'
                write(folder / 'input.json', dict(schema=str(schema_path), stats_path=str(statistics_path),
                                                  catalog_fills=fills, queries=batches[n], checkpoint_every=64,
                                                  include_statistics_output=False))
                (queue / f'{n:06d}.ticket').write_text(json.dumps([str(folder / 'input.json'), str(folder / 'result.json')]))
        phase(tag + ':pricing_requests')
        processes = min(workers, len(batches))

        def run(_):
            done = subprocess.run([str(ENGINE / 'estimate_index_queries'), '--queue', str(queue)],
                                  env={**os.environ, 'NEUG_ESTIMATOR_REUSE_CONTEXT': '0' if PER_VIEW else os.environ.get('INMEM_REUSE', '1')},
                                  capture_output=True, timeout=3600)
            if done.returncode:
                sys.stderr.write('estimator failed: ' + done.stderr.decode(errors='replace')[-3000:] + '\n')
            return done.returncode

        costs, waiting, stop = {}, set(range(len(batches))), threading.Event()

        def collect(final=False):
            for n in sorted(waiting):
                path = folder_root / 'batches' / f'{n:05d}' / 'result.json'
                if not path.exists():
                    continue
                result = read(path)
                if result.get('complete') is not True:
                    if final:
                        raise RuntimeError('Incomplete estimator result for batch %d' % n)
                    continue
                costs.update(batch_costs(batches[n], result, fills=batch_fills[n]))
                waiting.discard(n)

        def collector():
            while not stop.wait(0.2):
                collect()
        thread = threading.Thread(target=collector)
        thread.start()
        try:
            with ThreadPoolExecutor(max_workers=processes) as threads:
                failed = any(threads.map(run, range(processes)))
        finally:
            stop.set()
            thread.join()
        if failed or any(queue.glob('*.ticket')):
            raise RuntimeError('Estimator processes failed or left batch tickets')
        phase(tag + ':pricing_engine')
        collect(final=True)
        if set(costs) != needed:
            raise ValueError('Priced jobs differ from the demand set')
        for (qid, _), job_id in plan_jobs.items():
            if costs[job_id]['wire_columns'] != costs['baseline:' + qid]['wire_columns']:
                raise ValueError('Generated plan changed output contract: ' + job_id)
        if os.environ.get('INMEM_DUMP_COSTS') == '1':
            for job_id, cost in costs.items():
                if dumped_costs.setdefault(job_id, cost['work']) != cost['work']:
                    raise ValueError('A job priced differently in two budgets: ' + job_id)
        priced_queries = []
        for query in skeleton['queries']:
            priced, rest = [], []
            for plan in query['plans']:
                if (query['id'], plan['id']) in plan_jobs:
                    priced.append(dict(plan, cost=costs[plan_jobs[query['id'], plan['id']]]['work']))
                else:
                    rest.append(plan)
            row = dict(query, baseline_cost=costs['baseline:' + query['id']]['work'], plans=priced)
            if rest:
                row['unpriced_plans'] = rest
            priced_queries.append(row)
        problem = dict(skeleton, queries=priced_queries, budget_bytes=budget,
                       cost_coverage=dict(complete=True, scope='baselines_and_plans_deployable_at_demand_budget',
                                          demand_budget_bytes=budget, priced_job_count=len(needed)))
        phase(tag + ':pricing_assemble')
        return problem, dict(priced_jobs=len(needed), demanded_plans=len(plan_jobs), engine_batches=len(batches))

    problems, pricing = {}, {}
    for budget in budgets:
        problems[budget], pricing[budget] = price(budget)

    def greedy(budget):
        begun = time.monotonic()
        result = optimize(problems[budget],
                          max_heuristic_evaluations=int(os.environ.get('INMEM_GREEDY_EVALS', '10000')))
        return dict(selected=sorted(result['selected']), objective=result['objective'],
                    storage_bytes=result.get('storage_bytes'), seconds=time.monotonic() - begun)
    selections = dict(zip(budgets, run_forked(greedy, budgets, len(budgets))))
    phase('greedy')
    if os.environ.get('INMEM_DUMP_PROBLEMS') == '1':
        dumped_problems.update(problems)
    return selections, {str(b): v for b, v in pricing.items()}


budgets_all = budgets
dumped_costs = {}
dumped_problems = {}
try:
    generated = generate_bi() if kind == 'bi' else generate_lsqb()
    generation_seconds = time.monotonic() - started
    switch_to_main_tree()
    phase('switch_modules')
    selections, pricing = price_and_select(generated)
finally:
    shutil.rmtree(work, ignore_errors=True)
total = time.monotonic() - started
output.mkdir(parents=True)
builds = generated['builds']
for budget, chosen in selections.items():
    folder = output / f'{budget // 1_000_000}MB'
    folder.mkdir()
    for cid in chosen['selected']:
        (folder / f'{cid}.cypher').write_text('\n\n'.join(builds[cid]['commands']) + '\n')
summary = dict(dataset=kind, budgets_bytes=budgets, workers=workers, engine=str(ENGINE),
               counts=generated['counts'], enumerator_log=generated['enumerator_log'], pricing=pricing,
               phase_seconds={k: round(v, 3) for k, v in timing.items()},
               generation_seconds=round(generation_seconds, 3), total_seconds=round(total, 3),
               selections={str(b): s for b, s in selections.items()})
if dumped_costs:
    (output / 'costs.json').write_text(json.dumps(dumped_costs, sort_keys=True))
if os.environ.get('INMEM_DUMP_PREPARED') == '1':
    # After timing: what SF1 measurement needs (rendered jobs, plan components,
    # FILL builds, dependency enumeration), without re-running generation.
    (output / 'generated').mkdir()
    prep = generated['prepared']
    (output / 'generated/prepared.json').write_text(json.dumps(
        dict(pending_plans=prep['pending_plans'], jobs=prep['jobs']), default=str))
    (output / 'generated/native-builds.json').write_text(json.dumps(generated['builds'], default=str))
    (output / 'generated/native-enumeration.json').write_text(json.dumps(generated['enumeration'], default=str))
if dumped_problems:
    # Each budget's own priced model (only its demanded plans priced), written
    # after timing for the separate Greedy/OPT/FRQ selection runs.
    (output / 'problems').mkdir()
    for budget, problem in dumped_problems.items():
        (output / 'problems' / f'{budget}.json').write_text(json.dumps(problem, default=str))
(output / 'summary.json').write_text(json.dumps(summary, indent=2, default=str) + '\n')
print(json.dumps({k: summary[k] for k in ('counts', 'phase_seconds', 'generation_seconds', 'total_seconds')}))
