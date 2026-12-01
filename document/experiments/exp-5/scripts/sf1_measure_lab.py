"""Measure selected deployments against a fresh index-free SF1 baseline."""
import argparse
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import sys
import time
from datetime import datetime, timezone

SCRIPT_ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_ROOT / 'generators/bi'))
from myscripts.index_runtime_batches import collect_read_jobs, runner_environment  # noqa: E402
from myscripts.measure_index_runtime import EngineGuard, allocation_snapshot, ordered_result  # noqa: E402
from myscripts.statistics_collection_options import job_fields  # noqa: E402
from selection.hetionet_implicit_campaign import database_snapshot, require_snapshot, targets, verify_plan  # noqa: E402
from selection.hetionet_rewrite_rerun import clone_checked  # noqa: E402
from selection.indexed import measured  # noqa: E402
from selection.ldbc_runtime_experiment import build_order, storage_record  # noqa: E402
import subprocess  # noqa: E402

parser = argparse.ArgumentParser(description='Measure Exp-5 selections on independent SF1 database copies.')
parser.add_argument('kind', choices=('bi', 'lsqb'))
parser.add_argument('output', type=Path)
parser.add_argument('shard', type=int)
parser.add_argument('shards', type=int)
parser.add_argument('--engine', type=Path, required=True)
parser.add_argument('--database', type=Path, required=True, help='Index-free SF1 source database')
parser.add_argument('--selection', type=Path, required=True, help='Selection pipeline output')
parser.add_argument('--limits', type=Path, required=True, help='Native benchmark input with statistics_collection_limits')
parser.add_argument('--bi-history', type=Path, default=os.getenv('INMEM_BI_HISTORY', SCRIPT_ROOT.parent / 'inputs/bi-history'))
parser.add_argument('--lsqb-source', type=Path, default=os.getenv('INMEM_LSQB_SOURCE', SCRIPT_ROOT.parent / 'inputs/lsqb-history'))
args = parser.parse_args()
if args.shards < 1 or not 0 <= args.shard < args.shards:
    parser.error('shard must be in the range [0, shards)')
ENGINE = args.engine.resolve()
RUNNER = ENGINE / 'benchmark_index_queries'
kind, out = args.kind, args.output.resolve()
shard, shards = args.shard, args.shards
base = args.database.resolve()
mem_root = args.selection.resolve()


def read(path):
    return json.loads(Path(path).read_text())


def save(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    pending = path.with_suffix(path.suffix + '.tmp')
    pending.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n')
    pending.replace(path)


def tick(stage, **data):
    print(json.dumps(dict(stage=stage, utc=datetime.now(timezone.utc).isoformat(), **data)), flush=True)


limits = read(args.limits)['statistics_collection_limits']
if kind == 'bi':
    workload = read(args.bi_history / 'workload.json')['queries']
    queries = {q['id']: q['cypher'] for q in workload}
    counts = {q['id']: q['count'] for q in workload}
else:
    source = args.lsqb_source
    if (source / 'prepare').is_dir():
        source /= 'prepare'
    queries = {q['id']: q['cypher'] for q in read(source / 'job.json')['queries']}
    history = read(source / 'history.json')
    counts = {qid: sum(row['count'] for row in rows) for qid, rows in history.items()}
plans_root = mem_root / 'generated'
preparation_path = plans_root / 'prepared.json'
runs, warmup = int(os.environ.get('SF1_RUNS', 3)), int(os.environ.get('SF1_WARMUP', 1))
if set(counts) != set(queries):
    raise ValueError('History weights and query texts disagree')

builds = read(plans_root / 'native-builds.json')
enumeration = read(plans_root / 'native-enumeration.json')
TEXTS = out / 'deployment-texts.json'
if TEXTS.exists():
    pending = jobs = None
else:
    preparation = read(preparation_path)
    pending = {(p['query_id'], p['id']): p for p in preparation['pending_plans']}
    jobs = {j['id']: j for j in preparation['jobs']}
    del preparation
budgets = sorted(int(p.stem) for p in (mem_root / 'problems').glob('*.json'))

os.environ['LD_LIBRARY_PATH'] = str(ENGINE)
os.environ['OMP_NUM_THREADS'] = '1'
guard = EngineGuard(RUNNER)
if (ENGINE / 'libneug.so').resolve() not in guard.paths:
    raise ValueError('The runner did not resolve the staged library')
base_snapshot = database_snapshot(base)


@contextmanager
def timing_lock():
    out.mkdir(parents=True, exist_ok=True)
    with (out / 'timing.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def host_load():
    loads = Path('/proc/loadavg').read_text().split()[:3]
    return [float(x) for x in loads]


def native(database, folder, commands=(), probes=()):
    folder.mkdir(parents=True, exist_ok=True)
    ip, op = folder / 'input.json', folder / 'output.json'
    if ip.exists():
        raise ValueError('A prior native job exists: ' + str(folder))
    save(ip, dict(database=str(database), commands=list(commands), queries=list(probes),
                  warmup=0, runs=1, max_rows=100000, prepare_only=False, **job_fields(limits)))
    with (folder / 'runner.log').open('w') as log:
        subprocess.run([str(RUNNER), str(ip), str(op)], env=runner_environment(),
                       stdout=log, stderr=log, timeout=21600, check=True)
    result = read(op)
    if not result['complete'] or any(not row['ok'] for row in result['queries']):
        raise ValueError('Incomplete native job: ' + str(folder))
    return result


def clone(folder):
    database = folder / 'database'
    clone_checked(base, database, base_snapshot)
    # Open and checkpoint once, index-free, so first-open file growth is not
    # charged to the views built afterwards.
    probe = dict(id='ready', cypher='RETURN 1 AS ready', capture_logical_plan=True)
    opened = native(database, folder / 'open', commands=['RETURN 1 AS checkpoint_control'], probes=(probe,))
    verify_plan(opened['queries'][0], {}, False)
    return database


def sample(database, folder, texts, selected, oracle):
    """Time every query; texts: qid -> (mode, cypher)."""
    before = database_snapshot(database)
    folder.mkdir(parents=True, exist_ok=True)
    entries = [dict(stem=qid, query=dict(id=qid, cypher=cypher, ordered=ordered_result(queries[qid]),
                                         capture_logical_plan=True))
               for qid, (_, cypher) in sorted(texts.items())]
    started = time.monotonic()
    load_before = host_load()
    with timing_lock():
        raw = collect_read_jobs(RUNNER, database, entries, folder, batch_size=64, runs=runs, warmup=warmup,
                                max_rows=100000, timeout=3600, guard=guard, implicit_rewrite=False,
                                statistics_collection_limits=limits)
    seconds = time.monotonic() - started
    require_snapshot(database, before)
    expected = targets(builds, selected)
    rows, failures = {}, {}
    for qid, (mode, _) in sorted(texts.items()):
        try:
            observation = measured(raw[qid], runs, warmup)
            proof = verify_plan(raw[qid]['queries'][0], expected, False)
            if oracle is not None and observation['signature'] != oracle[qid]['signature']:
                raise ValueError('Typed result differs from the index-free baseline')
            samples = [s['elapsed_ms'] for s in raw[qid]['queries'][0]['samples'] if s['phase'] == 'timed']
            rows[qid] = dict(mode=mode, median_ms=observation['median_ms'], timed_ms=samples,
                             signature=observation['signature'], row_count=observation['row_count'],
                             plan_mentions_selected_candidates=proof.get('plan_mentions_selected_candidates'),
                             count=counts[qid])
        except (KeyError, ValueError) as error:
            failures[qid] = str(error)
    total = sum(counts[q] * r['median_ms'] for q, r in rows.items())
    result = dict(status='passed' if not failures else 'failed', failures=failures, queries=rows,
                  weighted_average_ms=total / sum(counts.values()) if not failures else None,
                  timing_wall_seconds=seconds, loadavg_before=load_before, loadavg_after=host_load())
    save(folder / 'validated.json', result)
    if failures:
        raise ValueError(f'{len(failures)} queries failed validation in {folder}')
    return result


results_path = out / 'shards' / f'{shard}.json'
results = read(results_path) if results_path.exists() else dict(dataset=kind, engine=str(ENGINE),
    runs=runs, warmup=warmup, base=str(base), shard=shard, shards=shards, configurations={}, budgets={})

# Index-free baseline on its own copy, measured by shard 0 only.
baseline_done = out / 'baseline-done.json'
if shard == 0 and not baseline_done.exists():
    folder = out / 'baseline'
    tick('baseline_start')
    database = clone(folder)
    allocation = allocation_snapshot(database)
    baseline = sample(database, folder / 'queries', {q: ('original', c) for q, c in queries.items()}, [], None)
    save(folder / 'allocation.json', allocation)
    save(baseline_done, dict(weighted_average_ms=baseline['weighted_average_ms'],
                             timing_wall_seconds=baseline['timing_wall_seconds']))
    tick('baseline_done', weighted_average_ms=baseline['weighted_average_ms'])
oracle = None  # read after the selections are built; shards may build before the baseline is done

# Group budget/method cases by their complete deployment (selection and
# per-query plans); deployments with the same selection share one build.
# OPT: single-thread CP-SAT without a Greedy start (opt_fair.py); FRQ: the new per-query
# index-coverage baseline (frq_v2.py).
METHODS = {'greedy1k': (mem_root / 'select-greedy1k', ''),
           'opt': (mem_root / 'select-opt', ''),
           'frq': (mem_root / 'select-frq-v2', 'frequency-index-coverage')}
import hashlib
if TEXTS.exists():
    deployments = {i: dict(selected=d['selected'], texts={q: tuple(v) for q, v in d['texts'].items()}, cases=d['cases'])
                   for i, d in read(TEXTS).items()}
else:
    deployments = {}
    for budget in budgets:
        for method, (method_root, folder_name) in METHODS.items():
            where = method_root / str(budget) / folder_name
            decision = read(where / 'deployment-selection.json') if (where / 'deployment-selection.json').exists() else read(where / 'selection.json')
            selected = sorted(decision['selected'])
            texts = {}
            for row in decision['query_plans']:
                qid = row['query']
                if row['plan'] is None:
                    texts[qid] = ('original', queries[qid])
                    continue
                plan = pending[qid, row['plan']]
                components = plan['evidence']['components']
                if len(components) != 1 or components[0]['owner'] != qid:
                    raise ValueError('Plan is not one complete job of its own query: ' + row['plan'])
                job = jobs[components[0]['job_id']]
                if job['parameter_types'] or not set(plan['requires']) <= set(selected):
                    raise ValueError('Plan is not a literal deployable query: ' + row['plan'])
                texts[qid] = ('selected_plan', job['cypher'])
            if set(texts) != set(queries):
                raise ValueError('Decision does not cover the history')
            key = json.dumps([selected, sorted((q, m, c) for q, (m, c) in texts.items())])
            identifier = hashlib.sha256(key.encode()).hexdigest()[:16]
            deployments.setdefault(identifier, dict(selected=selected, texts=texts, cases=[]))['cases'].append(
                [budget, method])
    save(TEXTS, {i: dict(selected=d['selected'], texts=d['texts'], cases=d['cases']) for i, d in deployments.items()})
    if shard < 0:
        tick('texts_written', deployments=len(deployments))
        sys.exit(0)
physical = {}
for identifier, deployment in deployments.items():
    physical.setdefault(tuple(deployment['selected']), []).append(identifier)
if shard == 0:
    save(out / 'deployments.json', {i: dict(selected=d['selected'], cases=d['cases'],
     plans={q: m for q, (m, _) in d['texts'].items()}) for i, d in deployments.items()})

ordered_groups = sorted(physical.items(), key=lambda item: (-len(item[0]), item[0]))
mine = ordered_groups[shard::shards]
tick('shard_plan', shard=shard, shards=shards, builds=len(mine), indexes=sum(len(g[0]) for g in mine))
for selected, identifiers in mine:
    if all(i in results['configurations'] for i in identifiers):
        continue
    selected = list(selected)
    build_id = hashlib.sha256(json.dumps(selected).encode()).hexdigest()[:16]
    folder = out / 'builds' / build_id
    tick('build_start', build=build_id, indexes=len(selected), deployments=identifiers)
    if (folder / 'build-complete.json').exists():
        database = folder / 'database'
        state = read(folder / 'build-complete.json')
        require_snapshot(database, state['snapshot'])
    else:
        database = clone(folder)
        before = allocation_snapshot(database)
        order = build_order(selected, enumeration)
        started = time.monotonic()
        probe = dict(id='ready', cypher='RETURN 1 AS ready', capture_logical_plan=True)
        built = native(database, folder / 'build', commands=[c for cid in order for c in builds[cid]['commands']],
                       probes=(probe,))
        verify_plan(built['queries'][0], targets(builds, selected), False)
        storage = storage_record(before, allocation_snapshot(database), builds, selected)
        save(folder / 'storage.json', storage)
        state = dict(selected=selected, build_seconds=time.monotonic() - started,
                     actual_storage_bytes=storage['actual_storage_bytes'], snapshot=database_snapshot(database))
        save(folder / 'build-complete.json', state)
    for identifier in identifiers:
        if identifier in results['configurations']:
            continue
        deployment = deployments[identifier]
        tick('deployment_start', deployment=identifier, cases=deployment['cases'])
        attempt = 0
        while (folder / f'queries-{identifier}-{attempt}').exists():
            attempt += 1
        while not baseline_done.exists():
            time.sleep(10)
        if oracle is None:
            oracle = read(out / 'baseline/queries/validated.json')['queries']
            results['baseline'] = read(baseline_done)
        measured_rows = sample(database, folder / f'queries-{identifier}-{attempt}', deployment['texts'],
                               selected, oracle)
        results['configurations'][identifier] = dict(
            cases=deployment['cases'], selected=selected, build=build_id, build_seconds=state['build_seconds'],
            validation_attempt=attempt,
            actual_storage_bytes=state['actual_storage_bytes'],
            weighted_average_ms=measured_rows['weighted_average_ms'],
            speedup=read(baseline_done)['weighted_average_ms'] / measured_rows['weighted_average_ms'],
            selected_plan_queries=sum(m == 'selected_plan' for m, _ in deployment['texts'].values()),
            timing_wall_seconds=measured_rows['timing_wall_seconds'])
        for budget, method in deployment['cases']:
            results['budgets'][f'{budget}/{method}'] = identifier
        save(results_path, results)
        tick('deployment_done', deployment=identifier,
             speedup=results['configurations'][identifier]['speedup'])
tick('complete')
