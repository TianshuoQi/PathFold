"""Run the missing small-budget cases on a verified, reusable database copy."""

from collections import Counter, defaultdict
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone

import yaml
from myscripts.index_runtime_batches import collect_read_jobs, runner_environment
from myscripts.measure_index_runtime import EngineGuard, allocation_snapshot
from myscripts.statistics_collection_options import job_fields
from selection.hetionet_implicit_campaign import database_snapshot, measured, require_snapshot, targets, verify_plan
from selection.hetionet_rewrite_rerun import clone_checked
from selection.ldbc_runtime_experiment import build_order, storage_record


runs = Path(os.environ.get('VIEW_SELECTION_RUNS', 'selection/runs')).resolve()
campaign = runs / 'view-selection-campaign'
small = campaign / 'small-budgets'
dataset = sys.argv[1]
# A later campaign (for example an added budget) may keep its own cases and
# results beside the published grid; the default is the published grid.
root = Path(os.environ.get('VIEW_SELECTION_CASE_ROOT', small / dataset)).resolve()
engine = Path(os.environ.get('NEUG_SMALL_GRID_ENGINE',
    str(campaign / 'engine-skylake'))).resolve()
parent = engine / 'benchmark_index_queries'
runner = Path(os.environ.get('NEUG_SMALL_GRID_RUNNER',
                              str(small / 'benchmark_index_queries_cache'))).resolve()
os.environ['LD_LIBRARY_PATH'] = str(engine)
os.environ['NEUG_INDEX_REWRITE_SEARCH_MODE'] = 'heuristic'
guard = EngineGuard(runner)
if (engine / 'libneug.so').resolve() not in guard.paths:
    raise ValueError('The benchmark did not resolve the frozen native library')
build_cpu = {'hetionet': 61, 'lsqb': 62, 'ldbc-bi': 63}[dataset]
os.sched_setaffinity(0, {build_cpu})


def read(path):
    return json.loads(path.read_text())


def save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    pending = path.with_suffix(path.suffix + '.tmp')
    pending.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n')
    pending.replace(path)


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def tick(stage, **data):
    print(json.dumps(dict(stage=stage, utc=datetime.now(timezone.utc).isoformat(), **data),
                     ensure_ascii=False), flush=True)


@contextmanager
def timing():
    with Path(os.environ.get('VIEW_SELECTION_TIMING_LOCK', runs / 'timing.lock')).open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        previous = os.sched_getaffinity(0)
        try:
            os.sched_setaffinity(0, {15})
            yield
        finally:
            os.sched_setaffinity(0, previous)


cases = read(root / 'cases.json')
bi_origin = runs / 'ldbc-bi-materialized-selection-2026-11-19.TV1KEV/selection'
hl_origin = runs / 'hetionet-lsqb-materialized-selection-2026-11-20.X8cW8B'
inputs = runs / 'generated-selection-v17-inputs-2026-11-06'
is_bi = dataset == 'ldbc-bi'
scope = campaign / 'single-part' / dataset
if is_bi:
    old = campaign / 'bi-v2/runtime'
    base, oracle_dir = old / 'common/database', old / 'baseline'
    builds_path = bi_origin / 'source/plans/native-builds.json'
    prepared_path = bi_origin / 'estimated/completed-preparation.json'
    limits = read(old / 'runtime-manifest.json')['statistics_collection_limits']
else:
    oracle_dir = campaign / 'baselines' / dataset
    base = oracle_dir / 'database'
    source = campaign / 'hl-timing-v1/hetionet/hetionet' if dataset == 'hetionet' else scope / 'lsqb'
    limits = read(source / 'runtime-config.json')['statistics_collection_limits']
    builds_path = (inputs / 'hetionet/plans/native-builds.json' if dataset == 'hetionet' else
                   hl_origin / 'lsqb-compatibility/native-builds-with-direct-counts.json')
    prior = 'hetionet-final/hetionet' if dataset == 'hetionet' else 'lsqb-direct-v8/lsqb'
    prepared_path = hl_origin / prior / 'estimated/completed-preparation.json'
oracle = read(oracle_dir / 'validated.json')['queries']
base_snapshot = database_snapshot(base)
builds = read(builds_path)
enumeration = dict(candidates=read(Path(read(scope / 'audit.json')['original_enumeration']))['candidates'])
prepared = read(prepared_path)
pending_plans = {(p['query_id'], p['id']): p for p in prepared['pending_plans']}
jobs = {p['id']: p for p in prepared['jobs']}
queries = {}
for file in oracle_dir.rglob('*-input.json'):
    payload = read(file)
    for query in payload.get('queries', ()):
        if query['id'] in oracle and query.get('cypher') and query.get('capture_logical_plan'):
            if query['id'] in queries:
                assert queries[query['id']] == query
            queries[query['id']] = query
assert set(queries) == set(oracle)
weights = {qid: oracle[qid]['count'] for qid in queries}
# Another request history (random_history.py) weights the same per-query
# medians by its observed counts, keyed by model query ID.
if os.environ.get('VIEW_SELECTION_WEIGHTS'):
    observed = read(Path(os.environ['VIEW_SELECTION_WEIGHTS']))['counts']
    weights = {qid: observed[oracle[qid].get('model_query_id') or qid] for qid in queries}
    if sum(weights.values()) != sum(observed.values()):
        raise ValueError('The history counts do not match the measured queries')
repetitions = 3 if is_bi else 5


def native(database, output, commands=(), probes=(), read_only=False):
    output.mkdir(parents=True, exist_ok=True)
    ip, op = output / 'input.json', output / 'output.json'
    assert not ip.exists()
    job = dict(database=str(database), commands=list(commands), queries=list(probes),
               warmup=0, runs=1, max_rows=100000, prepare_only=read_only, **job_fields(limits))
    save(ip, job)
    with (output / 'runner.log').open('w') as log:
        subprocess.run([str(parent), str(ip), str(op)], env=runner_environment(),
                       stdout=log, stderr=log, timeout=21600, check=True)
    result = read(op)
    if not result['complete'] or any(not row['ok'] for row in result['queries']):
        raise ValueError('Incomplete native job: ' + str(output))
    return result


def inspect(database, output, selected):
    probe = dict(id='ready', cypher='RETURN 1 AS ready', capture_logical_plan=True)
    row = native(database, output, probes=(probe,), read_only=True)['queries'][0]
    verify_plan(row, targets(builds, selected), False)
    return row['ready_fill_indexes']


def schema(database):
    graph = yaml.safe_load((database / 'graph.yaml').read_text())['schema']
    return {row['type_name']: {col['property_name'] for col in row.get('properties', ())}
            for kind in ('vertex_types', 'edge_types') for row in graph[kind]}


base_schema = schema(base)


def ident(name):
    return '`' + name.replace('`', '``') + '`'


def quoted(name):
    return "'" + name.replace('\\', '\\\\').replace("'", "\\'") + "'"


def drop_commands(previous, selected, registered):
    removed = set(previous) - set(selected)
    retained = set(previous) & set(selected)
    retained_targets = targets(builds, retained)
    removed_objects, commands, claimed = [], [], set()
    for cid in reversed(build_order(previous, enumeration)):
        if cid not in removed:
            continue
        for branch in reversed(builds[cid]['branches']):
            table = branch['target']
            columns = set(branch['value_columns'])
            if branch['presence_column']:
                columns.add(branch['presence_column'])
            matches = [entry for entry in registered if entry['table'] == table and
                       columns <= set(entry['target_columns'])]
            if len(matches) != 1 or matches[0]['name'] in claimed:
                raise ValueError('Ambiguous registered FILL ownership on ' + table)
            entry = matches[0]
            claimed.add(entry['name'])
            current = set(entry['target_columns'])
            if any(b['table'] == table and (not b['columns'] or current.intersection(b['columns']))
                   for branches in retained_targets.values() for b in branches):
                raise ValueError('Retained FILL owns the same physical target')
            commands.append(f'CALL drop_index({quoted(table)}, {quoted(entry["name"])}) RETURN *')
            if table not in base_schema:
                if not table.startswith('IVF_') or not any(
                        re.search(r'CREATE\s+REL\s+TABLE', ddl, re.I) for ddl in branch['ddl']):
                    raise ValueError('Cannot prove ownership of derived table ' + table)
                commands.append(f'DROP TABLE {ident(table)}')
                removed_objects.append((table, None))
            else:
                if not current or current.intersection(base_schema[table]):
                    raise ValueError('FILL target intersects original data: ' + table)
                if any(col not in columns and not col.startswith('__neug_fill_state_') for col in current):
                    raise ValueError('Unexpected materialized column on ' + table)
                for col in sorted(current):
                    commands.append(f'ALTER TABLE {ident(table)} DROP IF EXISTS {ident(col)}')
                    removed_objects.append((table, col))
    return commands, removed_objects


def remove_owned(database):
    if database.is_symlink() or database.parent != root or not (database / '.index-runtime-sandbox').is_file():
        raise ValueError('Only this campaign’s isolated copy may be deleted')
    shutil.rmtree(database)


def route(case, qid, selected):
    plan = case.get(qid)
    if plan is None:
        return None
    model_qid = oracle[qid].get('model_query_id') or qid
    record = pending_plans.get((model_qid, plan))
    if record is None:
        return None
    if not set(record['requires']) <= set(selected):
        raise ValueError('Selected plan dependencies are absent from the deployment')
    parts = record['evidence']['components']
    if len(parts) != 1 or parts[0]['owner'] != model_qid:
        return None
    job = jobs[parts[0]['job_id']]
    if job['parameter_types']:
        return None
    return job['cypher']


def sample(database, folder, case, selected):
    before = database_snapshot(database)
    decision = {r['query']: r['plan'] for r in read(Path(case['decision']))['query_plans']}
    plans = {qid: decision.get(oracle[qid].get('model_query_id') or qid) for qid in queries}
    rendered = {qid: route(plans, qid, selected) for qid in queries}
    successes, failures = {}, {}
    remaining = list(queries)
    for mode in ('selector_cache', 'heuristic', 'original_without_rewrite'):
        subset = [qid for qid in remaining if rendered[qid]] if mode == 'selector_cache' else remaining
        if not subset:
            continue
        entries = []
        for qid in subset:
            query = dict(queries[qid], observe_execution_plan=True)
            if mode == 'selector_cache':
                query['selector_cypher'] = rendered[qid]
            entries.append(dict(stem=qid, query=query))
        attempt = folder / mode
        attempt.mkdir(parents=True)
        raw = collect_read_jobs(runner, database, entries, attempt, batch_size=64,
            runs=repetitions, warmup=1, max_rows=100000, timeout=3600, guard=guard,
            implicit_rewrite=mode == 'heuristic', statistics_collection_limits=limits)
        for qid in subset:
            row = raw[qid]['queries'][0]
            try:
                plan_mode = 'selector_cache_hit' if mode == 'selector_cache' else 'first_execution_prepare'
                search = row.get('index_rewrite_search', {})
                if row.get('plan_capture_mode') != plan_mode or search.get('alternatives') != 0 or search.get('compared') is not False:
                    raise ValueError(row.get('cache_prime_error') or 'Wrong plan or rewrite mode')
                proof = verify_plan(row, targets(builds, selected), mode == 'heuristic')
                observation = measured(raw[qid], repetitions, 1)
                if observation['signature'] != oracle[qid]['signature']:
                    raise ValueError('Typed result differs from the no-index oracle')
                successes[qid] = dict(observation, **proof, mode=mode,
                    selector_plan_id=plans[qid], original_sha256=sha(queries[qid]['cypher']),
                    cached_cypher_sha256=sha(rendered[qid]) if mode == 'selector_cache' else None,
                    selector_cache_compile_ms=row.get('selector_cache_compile_ms'),
                    execution_prepare_ms=row['execution_prepare_ms'], samples=row['samples'])
            except (KeyError, ValueError) as error:
                failures.setdefault(qid, []).append(dict(mode=mode, reason=str(error)))
        remaining = [qid for qid in remaining if qid not in successes]
    require_snapshot(database, before)
    save(folder / 'validated.json', dict(queries=successes, failed_attempts=failures,
        status='passed' if not remaining else 'failed', unresolved=remaining))
    if remaining:
        raise ValueError(f'{len(remaining)} queries failed validation')
    total = sum(weights[qid] * item['median_ms'] for qid, item in successes.items())
    return dict(weighted_average_ms=total / sum(weights.values()), validated_queries=len(successes),
                rewrite_modes=dict(Counter(r['mode'] for r in successes.values())),
                used_views=sorted({cid for r in successes.values() for cid in r['plan_mentions_selected_candidates']}),
                status='passed')


groups = defaultdict(list)
for case in cases['cases']:
    if 'reused' not in case:
        groups[case['configuration_id']].append(case)
results_path = root / 'results.json'
completed = read(results_path)['completed'] if results_path.exists() else {}
database = root / 'database'
state_path = root / 'catalog-state.json'
state = read(state_path) if state_path.is_file() else None
if database.exists():
    if not state:
        raise ValueError('Partial database requires a fresh verified copy')
    require_snapshot(database, state['snapshot'])


def publish():
    rows = []
    for case in cases['cases']:
        row = {k: v for k, v in case.items() if k != 'reused'}
        if 'reused' in case:
            prior = case['reused']
            row.update({key: prior[key] for key in ('weighted_average_ms', 'validated_queries',
                        'actual_storage_bytes', 'speedup', 'status')})
            row['provenance'] = 'identical_previous_physical_configuration'
        elif case['configuration_id'] in completed:
            row.update(completed[case['configuration_id']])
            if row.get('actual_storage_bytes', 0) > row['budget_bytes']:
                row['status'] = 'actual_budget_exceeded'
            row['provenance'] = 'selector_cache_and_native_heuristic'
        else:
            row['status'] = 'pending'
        rows.append(row)
    save(results_path, dict(dataset=dataset, baseline=cases['baseline'], completed=completed, results=rows))


def fresh():
    sequence = len(list(root.glob('copy-*')))
    proof = root / f'copy-{sequence}'
    proof.mkdir()
    clone_checked(base, proof / 'database', base_snapshot)
    (proof / 'database').rename(database)
    return dict(snapshot=database_snapshot(database), before=allocation_snapshot(database), selected=[])


adopted_id = 'da15ea94de4b333024f3'
if is_bi and state is None and adopted_id in groups and adopted_id not in completed:
    previous = old / 'configurations' / adopted_id
    if (previous / 'database').exists():
        proof = read(previous / 'build-complete.json')
        require_snapshot(previous / 'database', proof['database_snapshot'])
        assert groups[adopted_id][0]['selected'] == proof['selected']
        (previous / 'database').rename(database)
        state = dict(snapshot=database_snapshot(database), selected=proof['selected'],
                     before=read(previous / 'allocation-before.json'))
        save(state_path, state)
        tick('built_configuration_adopted', configuration=adopted_id)

publish()
while remaining := set(groups) - set(completed):
    current = set(state['selected']) if state else set()
    cid = min(remaining, key=lambda id: (len(set(groups[id][0]['selected']) - current),
              -len(set(groups[id][0]['selected']) & current), groups[id][0]['budget_bytes'], id))
    group = groups[cid]
    selected = group[0]['selected']
    folder = root / 'configurations' / cid
    max_budget = max(c['budget_bytes'] for c in group)
    for attempt in range(2):
        block = folder / f'attempt-{attempt}'
        try:
            if state is None:
                state = fresh()
                save(state_path, state)
            require_snapshot(database, state['snapshot'])
            prior = state['selected']
            registered = inspect(database, block / 'catalog-before', prior)
            remove, objects = drop_commands(prior, selected, registered)
            additions = [view for view in build_order(selected, enumeration) if view not in prior]
            if remove or additions:
                save(block / 'transition.json', dict(removed=sorted(set(prior) - set(selected)),
                     retained=sorted(set(prior) & set(selected)), added=additions, removed_objects=objects))
                if remove:
                    native(database, block / 'drop', commands=remove)
                    current_schema = schema(database)
                    if any(table in current_schema if col is None
                           else col in current_schema.get(table, set()) for table, col in objects):
                        raise ValueError('Physical cleanup failed after checkpoint')
                if additions:
                    native(database, block / 'fill',
                           commands=[command for i in additions for command in builds[i]['commands']])
            inspect(database, block / 'catalog-after', selected)
            state.update(snapshot=database_snapshot(database), selected=selected)
            save(state_path, state)
            storage = storage_record(state['before'], allocation_snapshot(database), builds, selected)
            save(block / 'storage.json', storage)
            if storage['actual_storage_bytes'] > max_budget:
                raise ValueError('Measured catalog exceeds the largest applicable budget')
            tick('timing_start', configuration=cid, cases=[(c['budget_bytes'], c['method']) for c in group])
            with timing():
                output = sample(database, block / 'queries', group[0], selected)
            output['actual_storage_bytes'] = storage['actual_storage_bytes']
            output['speedup'] = cases['baseline']['weighted_average_ms'] / output['weighted_average_ms']
            completed[cid] = output
            break
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            save(block / 'failure.json', dict(reason=str(error)))
            tick('configuration_attempt_failed', configuration=cid, attempt=attempt, reason=str(error))
            if database.exists():
                remove_owned(database)
            state_path.unlink(missing_ok=True)
            state = None
            if attempt == 1:
                completed[cid] = dict(status='failed', error=str(error))
    publish()
    tick('configuration_done', configuration=cid, status=completed[cid]['status'],
         cases=[(c['budget_bytes'], c['method']) for c in group])

if database.exists():
    require_snapshot(database, state['snapshot'])
    remove_owned(database)
    save(root / 'database-archive.json', dict(status='owned_copy_removed', logs_retained=True))
tick('complete', passed=sum(r['status'] == 'passed' for r in read(results_path)['results']))
