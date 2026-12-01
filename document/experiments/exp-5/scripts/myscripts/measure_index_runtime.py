#!/usr/bin/env python3
"""Materialize and measure complete index rewrites in an isolated graph copy.

This collector implements an explicit tuple-row/reference physical backend.
It assigns new physical IDs: timings/storage must not be attributed to the
enumerator's original dense-property carriers. No row-work is converted to time.
"""
import argparse
import copy
import csv
from datetime import datetime, timezone, timedelta
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import yaml

if __package__:
    from .statistics_collection_options import job_fields
    from .enumerate_bi_history import validate_candidate_parameter_independence
    from .estimate_joint_index_plans import prepare_joint_jobs
    from .index_runtime_costs import build_runtime_profile, query_sha256, summarize_samples
    from .index_runtime_workload import bind_query_parameters, expand_execution_workload, schedule_instances
    from .index_native_materialization import native_realizations, BACKEND as NATIVE_BACKEND
    from .index_runtime_batches import INDEX_REWRITE_POLICY, collect_read_jobs, runner_environment, register_timeout_retry_policy
    from .index_source_baseline_reference import SourceBaselineReference
    from .index_plan_cost_pruning import register_plan_pruning_policy, SharedPlanCostPruner, measure_fixed_shared_plans
    from .index_workload_policy import shared_policy_problem
    from .rewrite_index_query import ident, tokens, top_keyword, render_query
else:
    from statistics_collection_options import job_fields
    from enumerate_bi_history import validate_candidate_parameter_independence
    from estimate_joint_index_plans import prepare_joint_jobs
    from index_runtime_costs import build_runtime_profile, query_sha256, summarize_samples
    from index_runtime_workload import bind_query_parameters, expand_execution_workload, schedule_instances
    from index_native_materialization import native_realizations, BACKEND as NATIVE_BACKEND
    from index_runtime_batches import INDEX_REWRITE_POLICY, collect_read_jobs, runner_environment, register_timeout_retry_policy
    from index_source_baseline_reference import SourceBaselineReference
    from index_plan_cost_pruning import register_plan_pruning_policy, SharedPlanCostPruner, measure_fixed_shared_plans
    from index_workload_policy import shared_policy_problem
    from rewrite_index_query import ident, tokens, top_keyword, render_query

BACKEND = 'materialized_tuple_rows_with_typed_graph_references_v1'
STORAGE_BASELINE = 'writable_clone_checkpoint_without_added_indexes_v1'


def dump(path, value):
    path = Path(path)
    temporary = path.with_name(path.name + '.tmp')
    temporary.write_text(json.dumps(value, indent=2, sort_keys=True) + '\n')
    temporary.replace(path)


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def align_prepared_result_columns(prepared, baselines):
    """Restore observed public result names without relaxing result equality.

    Unaliased expressions can expose binder-generated names such as
    ``_12_forum.id``. A different valid MATCH order changes those identities;
    explicit prepared plans must restore the same names as generated plans do.
    """
    prepared = copy.deepcopy(prepared)
    jobs = {job['id']: job for job in prepared['jobs']}
    restored = {}
    for plan in prepared['pending_plans']:
        owner = plan['query_id']
        if owner not in baselines:
            continue
        components = plan['evidence']['components']
        if len(components) != 1 or components[0].get('owner') != owner:
            continue
        jid = components[0].get('job_id')
        if jid not in jobs:
            continue
        columns = baselines[owner]['columns']
        if jid in restored:
            if restored[jid] != columns:
                raise ValueError('Shared prepared job has incompatible output columns: ' + jid)
            continue
        job = jobs[jid]
        rendered = render_query(job['cypher'], [], {}, {}, output_columns=columns)
        if rendered['status'] != 'rewritten':
            raise ValueError('Cannot restore prepared result columns: ' + rendered.get('reason', jid))
        job['result_column_restoration'] = {
            'original_query_sha256': query_sha256(job['cypher']),
            'baseline_columns': columns,
            'policy': 'Explicit RETURN aliases and equivalent ORDER BY references; values and types still validated'}
        job['cypher'] = rendered['cypher']
        restored[jid] = columns
    return prepared


def snapshot(database):
    return [(str(p.relative_to(database)), p.stat().st_size, p.stat().st_mtime_ns)
            for p in sorted(database.rglob('*')) if p.is_file()]


def clone_owned_database(database, sandbox, context):
    """Create a new disposable clone without inheriting the source's lock file."""
    database, sandbox = Path(database).resolve(), Path(sandbox).resolve()
    if sandbox.exists() or sandbox == database or database in sandbox.parents:
        raise ValueError('An owned clone must be new and outside the original database')
    subprocess.run(['cp', '-a', '--reflink=auto', str(database), str(sandbox)], check=True)
    (sandbox / '.index-runtime-sandbox').write_text(json.dumps({'source': str(database), 'context': context}))
    # cp preserves a live or stale reader lock. Its PID belongs to the source
    # database, never to this newly created directory. Unlink only this clone's
    # exact lock pathname after ownership is marked; never touch source locks.
    lock = sandbox / 'neugdb.lock'
    if lock.exists() or lock.is_symlink():
        lock.unlink()


def allocation_snapshot(database):
    return {str(path.relative_to(database)): path.stat().st_blocks * 512
            for path in database.rglob('*') if path.is_file()}


def allocation_growth(before, after):
    """Charge positive per-file growth; record deletions/shrinkage separately."""
    increases = {name: size - before.get(name, 0) for name, size in after.items()
                 if size > before.get(name, 0)}
    return {'allocated_file_growth_bytes': sum(increases.values()), 'file_growth_bytes': increases,
            'net_allocated_change_bytes': sum(after.values()) - sum(before.values())}


def normalize_owned_clone(runner, sandbox, folder, *, guard, timeout, statistics_collection_limits=None):
    """Measure index increments after the engine's baseline checkpoint layout.

    Opening an imported SF1 snapshot writable can expand existing data files
    at checkpoint, even without an index. Charge that layout transition to
    the common database baseline, never to whichever candidate builds first.
    """
    if not (Path(sandbox) / '.index-runtime-sandbox').is_file():
        raise ValueError('Writable normalization requires an explicitly owned clone')
    before = allocation_snapshot(sandbox)
    result = run_batch(runner, sandbox, [], folder, 'baseline-normalization',
                       commands=['RETURN 1'], runs=1, warmup=0, guard=guard, timeout=timeout,
                       statistics_collection_limits=statistics_collection_limits)
    if not result.get('complete') or result['process_status'] != 0:
        raise RuntimeError('Index-free clone normalization failed; index storage is unknown')
    after = allocation_snapshot(sandbox)
    record = {'policy': STORAGE_BASELINE, 'index_storage_bytes': 0,
              'source_allocated_bytes': sum(before.values()),
              'normalized_baseline_allocated_bytes': sum(after.values()),
              'normalization_growth': allocation_growth(before, after),
              'commands': ['RETURN 1'], 'changes_original_database': False}
    dump(folder / 'baseline-normalization.json', record)
    return record


class StorageBudgetExceeded(RuntimeError):
    """A completed candidate has consumed the remaining deployment budget."""
    def __init__(self, budget, storage, candidate):
        self.storage = storage
        self.candidate = candidate
        self.budget = budget
        super().__init__('budget_exceeded before first build: native definitions need positive space'
                         if not storage else f'budget_exceeded after {candidate}: '
                         f'{sum(s["value"] for s in storage.values())} > {budget} bytes')


class NativeMaterializationFailed(RuntimeError):
    """A native command failed; partial storage is not a deployment cost."""
    def __init__(self, candidate, storage, process_status):
        self.candidate = candidate
        self.storage = storage
        self.process_status = process_status
        super().__init__('Native materialization failed for ' + candidate +
                         '; incomplete sandbox cannot supply costs')


def materialize_native(runner, sandbox, builds, identifiers, folder, *, guard, timeout,
                       budget_bytes=None, statistics_collection_limits=None):
    if budget_bytes is not None and (isinstance(budget_bytes, bool) or
            not isinstance(budget_bytes, int) or budget_bytes < 0):
        raise ValueError('Native materialization budget must be a nonnegative integer')
    identifiers = sorted(set(identifiers))
    storage, statuses = {}, {}
    if budget_bytes == 0 and identifiers:
        # Every native definition needs positive catalog/allocation overhead.
        raise StorageBudgetExceeded(0, {}, 'before_first_build')
    for cid in identifiers:
        before = allocation_snapshot(sandbox)
        commands = builds[cid]['commands']
        result = run_batch(runner, sandbox, [], folder, 'native-build-' + cid,
                           commands=commands, runs=1, warmup=0, timeout=timeout, guard=guard,
                           statistics_collection_limits=statistics_collection_limits)
        statuses[cid] = {'complete': result.get('complete', False), 'process_status': result['process_status'],
                         'commands_sha256': fingerprint(commands)}
        dump(folder / 'native-build-status.json', statuses)
        if not result.get('complete') or result['process_status'] != 0:
            dump(folder / 'native-build-failure.json', {
                'status': 'build_failed', 'candidate_id': cid,
                'process_status': result['process_status'],
                'completed_candidates': sorted(storage),
                'remaining_candidates_not_built': sorted(set(identifiers) - statuses.keys()),
                'deployment_storage_bytes': None,
                'log': str(folder / ('native-build-' + cid + '.log'))})
            raise NativeMaterializationFailed(cid, storage, result['process_status'])
        growth = allocation_growth(before, allocation_snapshot(sandbox))
        ddl_count = sum(not command.lstrip().upper().startswith('FILL ') for command in commands)
        allowance = 4096 * max(1, ddl_count)
        storage[cid] = {'value': growth['allocated_file_growth_bytes'] + allowance,
            'unit': 'bytes', 'evidence': 'estimated', 'physical_access_context': NATIVE_BACKEND,
            'layout': NATIVE_BACKEND, **growth, 'metadata_allowance_bytes': allowance,
            'provenance': 'Native DDL/FILL positive per-file allocated block growth in this build order, plus explicit 4 KiB per DDL metadata allowance; not tuple-row storage'}
        dump(folder / 'native-storage-progress.json', storage)
        if budget_bytes is not None and sum(s['value'] for s in storage.values()) > budget_bytes:
            statuses[cid]['status'] = 'budget_exceeded'
            dump(folder / 'native-build-status.json', statuses)
            dump(folder / 'budget-stop.json', {'status': 'budget_exceeded',
                'budget_bytes': budget_bytes, 'candidate_id': cid,
                'actual_storage_bytes': sum(s['value'] for s in storage.values()),
                'remaining_candidates_not_built': sorted(set(identifiers) - storage.keys()),
                'check_boundary': 'after_each_completed_native_definition'})
            raise StorageBudgetExceeded(budget_bytes, storage, cid)
    return storage


class EngineGuard:
    """Pin the executable and actually resolved shared libraries before sampling."""
    def __init__(self, runner):
        output = subprocess.run(['ldd', str(runner)], capture_output=True, text=True, check=True).stdout
        paths = {runner.resolve()}
        for line in output.splitlines():
            match = re.search(r'(?:=>\s+)?(/[^\s]+)\s+\(', line)
            if match:
                paths.add(Path(match.group(1)).resolve())
        self.paths = sorted(paths)
        self.stats = self._stats()
        self.digest = self._digest()

    def _stats(self):
        return [(str(p), p.stat().st_size, p.stat().st_mtime_ns, p.stat().st_ino) for p in self.paths]

    def _digest(self):
        return fingerprint([(str(p), hashlib.sha256(p.read_bytes()).hexdigest()) for p in self.paths])

    def verify(self, full=False):
        if self._stats() != self.stats or full and self._digest() != self.digest:
            raise RuntimeError('Engine changed during collection; discard this measurement context')


def ordered_result(cypher):
    ts = tokens(cypher)
    returns = [i for i in range(len(ts)) if top_keyword(ts, i, {'RETURN'})]
    return bool(returns) and any(top_keyword(ts, i, {'ORDER'}) and
                                i + 1 < len(ts) and ts[i + 1]['text'].upper() == 'BY'
                                for i in range(returns[-1] + 1, len(ts)))


def stable_signature(raw):
    samples = raw.get('samples', [])
    signatures = {(s.get('row_count'), s.get('result_sha256'), s.get('schema_sha256'))
                  for s in samples if s.get('ok') is True}
    if not samples or len(signatures) != 1 or any(s.get('ok') is not True for s in samples):
        raise ValueError('Execution results must be stable in every warmup and timed sample')
    return next(iter(signatures))


def run_batch(runner, database, queries, folder, stem, *, commands=(), runs=5, warmup=1,
              max_rows=100000, timeout=180, guard=None, resume=False, cache_context=None,
              statistics_collection_limits=None):
    if guard:
        guard.verify()
    job = {'database': str(database), 'queries': queries, 'commands': list(commands),
           'runs': runs, 'warmup': warmup, 'max_rows': max_rows,
           'index_rewrite_policy': INDEX_REWRITE_POLICY, **job_fields(statistics_collection_limits)}
    ip, op = folder / (stem + '-input.json'), folder / (stem + '-output.json')
    checkpoint = folder / (stem + '-checkpoint.json')
    cache_key = fingerprint([job, timeout, cache_context, guard.digest if guard else None])
    mutable = bool(commands) or any(query.get('online_commands') for query in queries)
    if resume and not mutable and cache_context is not None and checkpoint.is_file():
        cached = json.loads(checkpoint.read_text())
        if cached.get('key') != cache_key:
            raise ValueError('Measurement checkpoint inputs/context differ: ' + stem)
        return {**cached['result'], 'checkpoint_reused': True}
    dump(ip, job)
    if op.exists():
        op.unlink()
    with (folder / (stem + '.log')).open('w') as log:
        try:
            process = subprocess.run([str(runner), str(ip), str(op)], stdout=log,
                                     stderr=subprocess.STDOUT, timeout=timeout, env=runner_environment())
            code = process.returncode
        except subprocess.TimeoutExpired:
            code = 'timeout'
    result = json.loads(op.read_text()) if op.exists() else {'complete': False, 'queries': []}
    result['process_status'] = code
    for key, expected in job_fields(statistics_collection_limits).items():
        if result.get('complete') is True and result.get(key) != expected:
            raise ValueError('Runtime statistics collection policy differs from request')
    if guard:
        guard.verify()
    if not mutable and cache_context is not None:
        dump(checkpoint, {'key': cache_key, 'result': result})
    return result


def row_realizations(enumeration, primary_keys=None):
    """Retain logical definitions but make this different physical layout explicit."""
    out = dict(enumeration)
    mapping, definitions, candidates, accesses = {}, {}, [], {}
    for original in enumeration['candidates']:
        c = copy.deepcopy(original)
        for node in c['nodes']:
            specs = {(primary_keys or {}).get(label) for label in node['labels']}
            if len(specs) == 1 and None not in specs:
                node['primary_key'], node['primary_key_type'] = next(iter(specs))
        cid = original['id'] + '-rows'
        suffix = hashlib.sha256(cid.encode()).hexdigest()[:20]
        mapping[original['id']] = cid
        c['enumerated_candidate_id'] = original['id']
        c['enumerated_storage'] = c['storage']
        c['storage'] = {'kind': 'materialized_rows', 'physical_access_context': BACKEND,
                        'row_label': 'IVR_ROW_' + suffix,
                        'key_relationship_types': ['IVR_REF_' + suffix + '_' + str(i) for i in range(len(c['keys']))]}
        c['id'] = cid
        c['definition_key'] = c['definition_key'] + '|runtime:' + BACKEND
        definitions[original['definition_key']] = c['definition_key']
        candidates.append(c)
        accesses[cid] = {**c['storage'], 'value_properties': ['value_' + str(i) for i in range(len(c['columns']))]}
    out['candidates'] = candidates
    out['uses'] = []
    for original in enumeration.get('uses', []):
        u = dict(original)
        u['candidate_ids'] = [mapping[x] for x in u['candidate_ids']]
        u['definitions'] = [definitions[x] for x in u['definitions']]
        out['uses'].append(u)
    out.pop('candidate_workload', None)
    return out, accesses


def scalar_csv(value, typ):
    if value is None:
        # CSV NULL behavior is backend-dependent; refuse rather than changing
        # nullable aggregates into empty strings, zeroes or non-null values.
        raise ValueError('Nullable stored values require a typed NULL import backend')
    if typ in ('TIMESTAMP', 'DATE'):
        if not isinstance(value, int):
            raise ValueError('Expected typed temporal output')
        if typ == 'DATE':
            return (datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(milliseconds=value)).date().isoformat()
        return (datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(milliseconds=value)).isoformat(timespec='milliseconds').replace('+00:00', '')
    if isinstance(value, bool):
        return 'true' if value else 'false'
    return value


def materialization_commands(candidate, exported, folder):
    """CSV bulk-load exact source rows, preserving duplicate key tuples."""
    access = candidate['storage']
    label, refs = access['row_label'], access['key_relationship_types']
    nodes = {n['binding']: n for n in candidate['nodes']}
    keys = [nodes[k] for k in candidate['keys']]
    columns = candidate['columns']
    scalar_types = {'BOOL', 'BOOLEAN', 'INT32', 'INT64', 'UINT32', 'UINT64', 'FLOAT', 'DOUBLE', 'STRING', 'TIMESTAMP', 'DATE'}
    if any(c['type'] not in scalar_types for c in columns):
        raise ValueError('Unsupported physical value type')
    for key in keys:
        if not key.get('primary_key') or key.get('primary_key_type') not in ('INT64', 'STRING'):
            raise ValueError('Materialization requires explicit INT64/STRING primary graph keys')
    values = []
    edge_rows = {}
    for row_id, row in enumerate(exported['rows']):
        if len(row) != len(keys) + len(columns):
            raise ValueError('Source output arity differs from keys/values')
        values.append([row_id] + [scalar_csv(v, c['type']) for v, c in zip(row[len(keys):], columns)])
        for i, (key, graph_value) in enumerate(zip(keys, row)):
            if not isinstance(graph_value, str):
                raise ValueError('Missing non-null graph key in materialized row')
            vertex = json.loads(graph_value)
            target = vertex.get('_LABEL', vertex.get('label', vertex.get('_label')))
            # Some result serializers omit labels for a single typed domain.
            if target is None and len(key['labels']) == 1:
                target = key['labels'][0]
            if target not in key['labels'] or key['primary_key'] not in vertex:
                raise ValueError('Graph key lacks its typed primary identifier')
            edge_rows.setdefault((i, target), []).append([row_id, vertex[key['primary_key']]])
    properties = ['id INT64'] + [ident('value_' + str(i)) + ' ' + c['type'] for i, c in enumerate(columns)]
    commands = ['CREATE NODE TABLE ' + ident(label) + '(' + ','.join(properties) + ', PRIMARY KEY(id))']
    def csv_file(name, header, rows):
        path = folder / (name + '.csv')
        with path.open('w', newline='') as stream:
            # NeuG's Arrow COPY reader enables backslash escaping. Keep quotes
            # doubled and backslashes escaped, and declare ESCAPE explicitly.
            writer = csv.writer(stream, delimiter='|', escapechar='\\', doublequote=True)
            writer.writerow(header)
            writer.writerows(rows)
        return path.resolve()
    path = csv_file(label, ['id'] + ['value_' + str(i) for i in range(len(columns))], values)
    csv_options = 'HEADER=true, DELIM="|", ESCAPE=' + json.dumps('\\')
    if values:
        commands.append('COPY ' + ident(label) + ' FROM ' + json.dumps(str(path)) + ' (' + csv_options + ')')
    for i, key in enumerate(keys):
        pairs = ','.join('FROM ' + ident(label) + ' TO ' + ident(target) for target in key['labels'])
        commands.append('CREATE REL TABLE ' + ident(refs[i]) + '(' + pairs + ')')
        for target in key['labels']:
            rows = edge_rows.get((i, target), [])
            if not rows:
                continue
            path = csv_file(refs[i] + '_' + target, ['from', 'to'], rows)
            commands.append('COPY ' + ident(refs[i]) + ' FROM ' + json.dumps(str(path)) +
                            ' (FROM=' + json.dumps(label) + ', TO=' + json.dumps(target) + ', ' + csv_options + ')')
    return commands, len(values)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--enumeration', required=True)
    parser.add_argument('--backend', choices=['rows', 'native'], default='rows')
    parser.add_argument('--candidate-allowlist', help='JSON list of physical or original candidate IDs allowed to materialize')
    parser.add_argument('--database', required=True)
    parser.add_argument('--schema', help='Exported YAML schema; defaults to database/graph.yaml')
    parser.add_argument('--runner', default='build/examples/cpp/benchmark_index_queries')
    parser.add_argument('--output', required=True)
    parser.add_argument('--query-prefix', action='append', default=[])
    parser.add_argument('--manifest', default='examples/cpp/query_templates/ldbc-bi/enumeration/manifest-with-provenance.json')
    parser.add_argument('--max-parameters-per-template', type=int,
                        help='Deterministic pilot cap; unmeasured parameter instances stay explicitly unknown')
    parser.add_argument('--prepared-plans', help='Optional shared complete-query plan proposals in prepare_joint_jobs format')
    parser.add_argument('--materialize-only', action='store_true',
                        help='Stop after baseline validation and candidate builds; retain storage and prepared plans for estimated-cost selection')
    parser.add_argument('--resume', action='store_true', help='Reuse matching immutable measurement checkpoints and a completed sandbox')
    parser.add_argument('--max-plans', type=int, default=4)
    parser.add_argument('--max-views', type=int, default=3)
    parser.add_argument('--max-combinations', type=int, default=8192)
    parser.add_argument('--max-rows', type=int, default=100000)
    parser.add_argument('--runs', type=int, default=5)
    parser.add_argument('--warmup', type=int, default=1,
                        help='Warmup executions per query; --runs 1 --warmup 0 selects the explicit single-shot protocol')
    parser.add_argument('--query-batch-size', type=int, default=1,
                        help='Read-only queries per process, each with its own progress deadline and checkpoint')
    parser.add_argument('--timeout-seconds', type=int, default=180)
    parser.add_argument('--retry-timeout-seconds', type=int,
                        help='With query-batch-size > 1, retry only timed-out reads once using this longer deadline')
    parser.add_argument('--source-baseline-reference', help='Completed collector/deployment directory containing verified original-database baseline evidence')
    parser.add_argument('--prune-baseline-dominated-plans', action='store_true',
                        help='With query-batch-size > 1, stop a fixed shared-query plan once its measured weighted cost lower bound reaches the full baseline')
    parser.add_argument('--build-timeout-seconds', type=int, default=600,
                        help='Separate hard deadline per native candidate or row import batch')
    parser.add_argument('--budget-bytes', type=int, default=29836803)
    parser.add_argument('--allow-partial-workload', action='store_true')
    args = parser.parse_args(argv)
    if args.max_parameters_per_template is not None and args.max_parameters_per_template <= 0:
        parser.error('Parameter cap must be positive')
    if args.runs < 1 or args.warmup < 0 or min(args.max_plans, args.max_views, args.max_combinations, args.max_rows, args.timeout_seconds, args.build_timeout_seconds, args.query_batch_size) <= 0:
        parser.error('Positive search limits, at least one timed run, and a nonnegative warmup count are required')
    if args.retry_timeout_seconds is not None and (args.query_batch_size <= 1 or args.retry_timeout_seconds <= args.timeout_seconds):
        parser.error('Retry requires query-batch-size > 1 and a timeout greater than --timeout-seconds')
    if args.source_baseline_reference and args.query_batch_size <= 1:
        parser.error('Source baseline references require query-batch-size > 1')
    if args.prune_baseline_dominated_plans and args.query_batch_size <= 1:
        parser.error('Plan cost pruning requires query-batch-size > 1')
    database, runner, folder = Path(args.database).resolve(), Path(args.runner).resolve(), Path(args.output).resolve()
    if not (database / 'schema').is_file() or not runner.is_file():
        parser.error('Existing graph database and built runner are required')
    if folder == database or database in folder.parents:
        parser.error('Output must be outside the original database')
    folder.mkdir(parents=True, exist_ok=True)
    sandbox = folder / 'sandbox-db'
    if sandbox.exists() and not args.resume:
        parser.error('Use a new output directory or --resume; an existing sandbox is never overwritten')
    before = snapshot(database)
    guard = EngineGuard(runner)
    engine_hash = guard.digest
    enum = json.loads(Path(args.enumeration).read_text())
    validate_candidate_parameter_independence(enum)
    manifest = json.loads(Path(args.manifest).read_text()) if args.manifest else {}
    session = {'database': str(database), 'dataset': fingerprint(before), 'engine': engine_hash,
               'storage_baseline_policy': STORAGE_BASELINE,
               'index_rewrite_policy': INDEX_REWRITE_POLICY,
               'enumeration': hashlib.sha256(Path(args.enumeration).read_bytes()).hexdigest(),
               'manifest': fingerprint(manifest), 'backend': args.backend, 'runs': args.runs, 'max_rows': args.max_rows,
               'build_timeout_seconds': args.build_timeout_seconds,
               'max_plans': args.max_plans, 'max_views': args.max_views, 'max_combinations': args.max_combinations,
               'prepared_plans': hashlib.sha256(Path(args.prepared_plans).read_bytes()).hexdigest() if args.prepared_plans else None,
               'candidate_allowlist': hashlib.sha256(Path(args.candidate_allowlist).read_bytes()).hexdigest() if args.candidate_allowlist else None,
               'query_prefix': args.query_prefix, 'max_parameters_per_template': args.max_parameters_per_template}
    if args.schema:
        session['external_schema'] = {'path': str(Path(args.schema).resolve()),
                                      'sha256': hashlib.sha256(Path(args.schema).read_bytes()).hexdigest()}
    if args.query_batch_size != 1:
        session['query_batch_size'] = args.query_batch_size
    if args.warmup != 1:
        session['warmup'] = args.warmup
    retry_policy = register_timeout_retry_policy(folder, args.timeout_seconds, args.retry_timeout_seconds)
    pruning_policy = register_plan_pruning_policy(folder, args.prune_baseline_dominated_plans)
    source_reference = (SourceBaselineReference(args.source_baseline_reference, folder,
        database=database, dataset=fingerprint(before), engine=engine_hash, runs=args.runs,
        warmup=args.warmup,
        query_batch_size=args.query_batch_size, max_rows=args.max_rows,
        timeout=args.timeout_seconds, retry_policy=retry_policy) if args.source_baseline_reference else None)
    if source_reference is not None:
        session['source_baseline_reference'] = source_reference.identity
    session_path = folder / 'collection-session.json'
    if session_path.exists():
        if not args.resume or json.loads(session_path.read_text()) != session:
            parser.error('Existing collection has different immutable inputs; use a new output directory')
    else:
        if sandbox.exists():
            parser.error('Cannot resume an unverified preexisting sandbox')
        dump(session_path, session)
    # A resumed collection can append this policy without invalidating existing
    # successful measurements or changing the original immutable session/cache.
    def batch(*positional, **keywords):
        keywords.setdefault('warmup', args.warmup)
        return run_batch(*positional, guard=guard, resume=args.resume,
                         cache_context=fingerprint(session), **keywords)
    def read_jobs(db, entries):
        return collect_read_jobs(runner, db, entries, folder, batch_size=args.query_batch_size,
            runs=args.runs, warmup=args.warmup, max_rows=args.max_rows, timeout=args.timeout_seconds,
            guard=guard, resume=args.resume, cache_context=fingerprint(session),
            retry_timeout_seconds=args.retry_timeout_seconds)
    probe = batch(runner, database, [{'id': 'temporal-literals', 'export_rows': True,
        'cypher': "RETURN CAST('2012-01-01T00:00:00.123','TIMESTAMP') AS t, "
                  "CAST('2012-01-01','DATE') AS d, "
                  "CAST('2012-01-01','TIMESTAMP') + CAST('100 DAYS','INTERVAL') AS w"}],
        folder, 'semantic-preflight', runs=1, warmup=0)
    if (not probe['complete'] or not probe['queries'] or not probe['queries'][0]['ok'] or
            probe['queries'][0].get('rows') != [[1325376000123, 1325376000000, 1334016000000]] or
            probe['queries'][0].get('types') != [10, 11, 10]):
        raise RuntimeError('Typed temporal literal/interval execution preflight failed')
    schema = yaml.safe_load(Path(args.schema or database / 'graph.yaml').read_text())
    primary_keys = {}
    for vertex in schema['schema']['vertex_types']:
        keys = vertex.get('primary_keys', [])
        if len(keys) != 1:
            continue
        prop = next(p for p in vertex['properties'] if p['property_name'] == keys[0])
        typ = prop['property_type']
        if typ.get('primitive_type') == 'DT_SIGNED_INT64':
            primary_keys[vertex['type_name']] = (keys[0], 'INT64')
        elif 'string' in typ:
            primary_keys[vertex['type_name']] = (keys[0], 'STRING')
    if args.backend == 'native':
        enum, accesses, native_builds, realization_failures = native_realizations(enum, primary_keys)
        backend = NATIVE_BACKEND
        prior_builds = folder / 'native-builds.json'
        if args.resume and prior_builds.is_file() and fingerprint(json.loads(prior_builds.read_text())) != fingerprint(native_builds):
            raise ValueError('Native build definitions changed; the completed sandbox and timings cannot be reused')
        dump(folder / 'native-builds.json', native_builds)
    else:
        enum, accesses = row_realizations(enum, primary_keys)
        native_builds, realization_failures, backend = {}, {}, BACKEND
    shared_enum = enum
    enum, mapping = expand_execution_workload(shared_enum, manifest)
    dump(folder / 'execution-enumeration.json', enum)
    candidates = {c['id']: c for c in enum['candidates']}
    allowed = set(candidates)
    if args.candidate_allowlist:
        supplied = json.loads(Path(args.candidate_allowlist).read_text())
        if not isinstance(supplied, list) or any(not isinstance(cid, str) for cid in supplied):
            parser.error('Candidate allowlist must be a JSON list of physical/original IDs')
        known = set(candidates) | {c['enumerated_candidate_id'] for c in candidates.values()}
        if set(supplied) - known:
            parser.error('Unknown candidate allowlist IDs: ' + ', '.join(sorted(set(supplied) - known)))
        allowed = {cid for cid, candidate in candidates.items()
                   if cid in supplied or candidate['enumerated_candidate_id'] in supplied}
    dump(folder / 'candidate-schedule.json', {'allowed': sorted(allowed),
        'excluded': sorted(set(candidates) - allowed), 'materialization_allowlist': args.candidate_allowlist,
        'excluded_costs': 'unknown/unmeasured, never zero; no plan requiring excluded views is measured'})
    queries = {q['id']: q for q in enum['input']['queries'] if q.get('role') != 'computation_source'}
    requested = schedule_instances(enum, args.query_prefix, args.max_parameters_per_template)
    dump(folder / 'measurement-schedule.json', {
        'requested_instances': [q['id'] for q in requested], 'total_instances': len(queries),
        'requested_arrivals': sum(e['count'] for q in requested for e in q['executions']),
        'total_arrivals': enum['execution_expansion']['arrivals'],
        'parameter_cap_per_template': args.max_parameters_per_template,
        'policy': 'Deterministic parameter-hash ordering, no outcome-based sampling; no extrapolation to omitted instances'})
    failures, baselines, representative = dict(realization_failures), {}, {}
    baseline_entries = [{'stem': 'baseline-' + query['id'],
        'query': {'id': query['id'], 'cypher': query['cypher'], 'ordered': ordered_result(query['cypher'])}}
        for query in requested if not query.get('computation_source_query_ids')]
    baseline_batches, missing_baselines = {}, []
    for entry in baseline_entries:
        referenced = source_reference.lookup(entry['query']['id'], entry['query']) if source_reference else None
        if referenced is None:
            missing_baselines.append(entry)
        else:
            baseline_batches[entry['stem']] = referenced
    if args.query_batch_size > 1:
        baseline_batches.update(read_jobs(database, missing_baselines))
    for query in requested:
        qid = query['id']
        if query.get('computation_source_query_ids'):
            failures[qid] = 'Online producer pipeline collection is not implemented by this collector'
            continue
        raw = (baseline_batches['baseline-' + qid] if args.query_batch_size > 1 else
            batch(runner, database, [{'id': qid, 'cypher': query['cypher'], 'ordered': ordered_result(query['cypher'])}], folder,
                  'baseline-' + qid, runs=args.runs, max_rows=args.max_rows, timeout=args.timeout_seconds))
        if raw['complete'] and raw['queries'] and raw['queries'][0]['ok']:
            try:
                stable_signature(raw['queries'][0])
                baselines[qid] = raw['queries'][0]
                representative.setdefault(query['shared_query_id'], raw['queries'][0])
            except ValueError as error:
                failures[qid] = str(error)
        else:
            failures[qid] = raw
        dump(folder / 'collection-progress.json', {'phase': 'baselines', 'measured_instances': len(baselines),
             'requested_instances': len(requested), 'failed_instances': len(failures), 'last_query': qid})
    estimates = {qid: {'work': 1} for qid in representative}  # Presence only; no estimated work is priced.
    planning_enum = dict(shared_enum)
    planning_enum['uses'] = [use for use in shared_enum.get('uses', []) if set(use['candidate_ids']) <= allowed]
    prepared = (json.loads(Path(args.prepared_plans).read_text()) if args.prepared_plans else
        prepare_joint_jobs(planning_enum, candidates, accesses, estimates, max_views=args.max_views,
            max_plans=args.max_plans, max_combinations=args.max_combinations,
            baseline_plans={'baseline:' + qid: {'columns': q['columns']} for qid, q in representative.items()}))
    proposals = prepared['pending_plans']
    prepared['pending_plans'] = [p for p in proposals
                                if p['query_id'] in representative and set(p['requires']) <= allowed]
    prepared['unmeasured_plan_exclusions'] = [
        {'id': p['id'], 'query_id': p['query_id'],
         'reason': 'No successful requested baseline' if p['query_id'] not in representative else 'Candidate excluded by materialization allowlist'}
        for p in proposals if p['query_id'] not in representative or not set(p['requires']) <= allowed]
    if args.prepared_plans:
        prepared = align_prepared_result_columns(prepared, representative)
    dump(folder / 'prepared.json', prepared)
    enum['plan_generation'] = {
        'complete': False,
        'truncated': any(q.get('truncated', False) for q in prepared['queries'].values()),
        'limits': prepared['limits'], 'queries': prepared['queries'],
        'missing_baselines': prepared['missing_baselines'],
        'candidate_allowlist': {'allowed': sorted(allowed), 'excluded': sorted(set(candidates) - allowed)},
        'unmeasured_plan_exclusions': prepared['unmeasured_plan_exclusions'],
        'scope': 'Bounded complete-query proposals; only subsequently executed and validated plans are priced'}
    needed = {cid for p in prepared['pending_plans'] for cid in p['explicit_views']}
    if args.backend == 'native':
        source_rows = {cid: None for cid in sorted(needed) if cid in native_builds}
        for cid in needed - set(native_builds):
            failures[cid] = realization_failures.get(cid, 'No native build rendering')
        commands = []
    else:
        source_rows, commands = {}, []
        for cid in sorted(needed):
            raw = batch(runner, database, [{'id': cid, 'cypher': candidates[cid]['source_query'], 'export_rows': True}],
                            folder, 'source-' + cid, runs=1, warmup=0, max_rows=args.max_rows, timeout=args.timeout_seconds)
            try:
                if not raw['complete'] or not raw['queries'] or not raw['queries'][0]['ok']:
                    detail = raw['queries'][0].get('error') if raw['queries'] else None
                    raise ValueError('Source execution incomplete or failed: ' + str(detail or raw['process_status']))
                setup, count = materialization_commands(candidates[cid], raw['queries'][0], folder)
                commands.extend(setup)
                source_rows[cid] = count
            except (KeyError, TypeError, ValueError, OverflowError) as error:
                failures[cid] = str(error)
    materialized_state = folder / 'materialization-state.json'
    build_fingerprint = fingerprint({cid: native_builds[cid]['commands'] for cid in source_rows}) if args.backend == 'native' else fingerprint({
        'commands': commands, 'csv': [(path.name, hashlib.sha256(path.read_bytes()).hexdigest()) for path in sorted(folder.glob('*.csv'))]})
    if sandbox.exists():
        if not materialized_state.is_file():
            raise RuntimeError('Interrupted materialization has no completed checkpoint; use a new output folder. Read-only checkpoints remain available.')
        state = json.loads(materialized_state.read_text())
        if state['source_rows'] != source_rows or state['snapshot'] != [list(row) for row in snapshot(sandbox)]:
            raise RuntimeError('Completed sandbox or source rows changed; cached timings cannot be reused')
        if state.get('build_fingerprint', build_fingerprint if args.backend == 'native' else None) != build_fingerprint:
            raise RuntimeError('Materialization commands or typed CSV values differ from completed checkpoint')
        if state.get('storage_baseline_policy') != STORAGE_BASELINE:
            raise RuntimeError('Storage was not measured against a normalized index-free clone')
        storage = state['storage']
    else:
        clone_owned_database(database, sandbox, backend)
        normalize_owned_clone(runner, sandbox, folder, guard=guard, timeout=args.build_timeout_seconds)
        if args.backend == 'native':
            storage = materialize_native(runner, sandbox, native_builds, source_rows, folder,
                                         guard=guard, timeout=args.build_timeout_seconds)
        else:
            built = batch(runner, sandbox, [], folder, 'materialize', commands=commands, runs=1,
                              warmup=0, timeout=args.build_timeout_seconds)
            if not built['complete'] or built['process_status'] != 0:
                dump(folder / 'collection-failures.json', failures)
                raise RuntimeError('Materialization failed; inspect materialize.log. No partial costs are accepted.')
            storage = {}
            for cid, count in source_rows.items():
                tokens = [accesses[cid]['row_label']] + accesses[cid]['key_relationship_types']
                files = [p for p in sandbox.rglob('*') if p.is_file() and any(token in p.name for token in tokens)]
                allocated = sum(p.stat().st_blocks * 512 for p in files)
                if not files:
                    failures['storage:' + cid] = 'No physical files found for this layout; storage remains unknown'
                    continue
                # Per-object schema metadata shares existing files. Charge a visible
                # conservative allowance; do not call the total an exact byte measure.
                allowance = 4096 * (1 + len(accesses[cid]['key_relationship_types']))
                storage[cid] = {'value': max(1, allocated + allowance), 'unit': 'bytes', 'evidence': 'estimated',
                    'physical_access_context': backend, 'layout': BACKEND, 'record_count': count,
                    'allocated_table_file_bytes': allocated, 'metadata_allowance_bytes': allowance,
                    'provenance': 'Actual allocated files for new row/reference labels plus explicit 4 KiB per-object metadata allowance; original dense-property estimates not reused'}
        dump(materialized_state, {'source_rows': source_rows, 'storage': storage, 'snapshot': snapshot(sandbox),
                                  'build_fingerprint': build_fingerprint, 'storage_baseline_policy': STORAGE_BASELINE})
    if args.materialize_only:
        guard.verify(full=True)
        if snapshot(database) != before:
            raise RuntimeError('Original database changed during candidate materialization')
        dump(folder / 'materialization-completed.json', {
            'materialized_candidates': len(source_rows), 'requested_candidates': len(needed),
            'failures': failures, 'storage_baseline_policy': STORAGE_BASELINE,
            'source_database_unchanged': True, 'alternative_query_timings_collected_in_this_invocation': False})
        print(json.dumps({'status': 'materialized' if not failures else 'incomplete',
                          'materialized_candidates': len(source_rows)}))
        return 0 if not failures and len(source_rows) == len(needed) else 2
    context = {'id': 'runtime-' + fingerprint([before, engine_hash, str(folder), sorted(source_rows)])[:20],
               'dataset': str(database), 'parameter_distribution': 'Shared parameter-independent candidate catalog; exact typed execution instances with observed per-instance arrivals',
               'resources': 'One engine thread, shared host, warm repeated queries, database open excluded',
               'fingerprints': {'dataset': fingerprint(before), 'engine': engine_hash,
                   'parameters': fingerprint({k: q['cypher'] for k, q in queries.items()}),
                   'resources': fingerprint([os.uname().nodename, 1, args.runs, INDEX_REWRITE_POLICY])},
               'physical_access_context': backend, 'semantic_validation': 'passed',
               'storage_baseline_policy': STORAGE_BASELINE,
               'index_rewrite_policy': INDEX_REWRITE_POLICY,
               'semantic_validation_scope': 'Typed temporal sentinel plus full-result differential validation for each admitted complete query; not an engine-wide correctness proof',
               'semantic_preflight_sha256': fingerprint(probe),
               'materialized_candidate_ids': sorted(source_rows),
               'catalog_scope': 'All successfully materialized candidates coexist during measurement; selected subsets require deployment retesting'}
    context['query_batch_size'] = args.query_batch_size
    context['measurement_protocol'] = {'timed_runs': args.runs, 'warmup_runs': args.warmup}
    if args.query_batch_size > 1:
        context['fingerprints']['resources'] = fingerprint([os.uname().nodename, 1, args.runs, args.query_batch_size, INDEX_REWRITE_POLICY])
        context['resources'] += '; up to ' + str(args.query_batch_size) + ' warm query groups share one database open'
    if args.warmup != 1:
        context['fingerprints']['resources'] = fingerprint([context['fingerprints']['resources'], {'warmup_runs': args.warmup}])
        context['resources'] = ('One engine thread, shared host; ' + str(args.runs) + ' timed runs and ' +
            str(args.warmup) + ' warmups per query; database open excluded; batch size ' + str(args.query_batch_size))
    if retry_policy is not None:
        context['timeout_retry_policy'] = retry_policy
        context['id'] = 'runtime-' + fingerprint([context['id'], retry_policy])[:20]
        context['fingerprints']['resources'] = fingerprint([context['fingerprints']['resources'], retry_policy])
        context['resources'] += '; all timeouts receive one fixed longer retry'
    if source_reference is not None:
        context['source_baseline_reference'] = source_reference.identity
    if pruning_policy is not None:
        context['plan_cost_pruning_policy'] = pruning_policy
        context['id'] = 'runtime-' + fingerprint([context['id'], pruning_policy])[:20]
    measurements = {'context': context, 'queries': {}}
    def record(qid, text, raw):
        result = {'context_id': context['id'], 'engine_fingerprint': engine_hash,
                'physical_access_context': backend, 'original_query_sha256': query_sha256(queries[qid]['cypher']),
                'query_sha256': query_sha256(text), 'cost_scope': 'whole_query', 'samples': raw.get('samples', []),
                'shared_query_id': queries[qid]['shared_query_id'],
                'parameter_sha256': queries[qid]['parameter_sha256']}
        if 'retry_provenance' in raw:
            result['retry_provenance'] = raw['retry_provenance']
        return result
    # Recheck/re-time baselines and alternatives in the identical materialized
    # catalog. Result isolation must hold against the original graph baseline.
    job_map = {j['id']: j for j in prepared['jobs']}
    def instance_jobs(qid):
        shared_qid = queries[qid]['shared_query_id']
        eligible = [p for p in prepared['pending_plans'] if p['query_id'] == shared_qid and set(p['requires']) <= set(storage)]
        ordered = ordered_result(queries[qid]['cypher'])
        jobs = [{'id': 'baseline', 'cypher': queries[qid]['cypher'], 'ordered': ordered}]
        for plan in eligible:
            components = plan['evidence']['components']
            if len(components) != 1 or 'job_id' not in components[0]:
                continue
            source = job_map[components[0]['job_id']]
            jobs.append({'id': plan['id'], 'cypher': bind_query_parameters(source['cypher'], queries[qid]['parameter_spec'], queries[qid]['parameters']), 'ordered': ordered})
        return eligible, jobs
    pruner, dominated_plans = None, set()
    if pruning_policy is not None:
        # Every catalog baseline is collected before any lower-bound decision.
        # Full requested shared support includes unsuccessful source baselines:
        # those groups therefore cannot receive an invalid dominance proof.
        baseline_entries = [{'stem': 'measure-' + qid + '-' + fingerprint('baseline')[:12],
                             'query': instance_jobs(qid)[1][0]} for qid in baselines]
        measure_batches = read_jobs(sandbox, baseline_entries)
        catalog_baselines, baseline_seconds = {}, {}
        for qid in baselines:
            sample = measure_batches['measure-' + qid + '-' + fingerprint('baseline')[:12]]
            try:
                if not sample.get('complete') or sample.get('process_status') != 0 or len(sample.get('queries', [])) != 1:
                    raise ValueError('Catalog baseline execution remains unknown')
                row = sample['queries'][0]
                if stable_signature(row) != stable_signature(baselines[qid]):
                    raise ValueError('Catalog baseline differs from original query results')
                stats = summarize_samples(record(qid, queries[qid]['cypher'], row), context,
                                          min_samples=args.runs, min_warmup=args.warmup)
                baseline_seconds[qid], catalog_baselines[qid] = stats['seconds'], row
            except (ValueError, KeyError, TypeError) as error:
                failures['measure:' + qid] = str(error)
        pruner = SharedPlanCostPruner(requested, prepared['pending_plans'], baseline_seconds)
        plan_entries = {plan['id']: [] for plan in prepared['pending_plans']}
        for qid in baselines:
            for job in instance_jobs(qid)[1][1:]:
                plan_entries[job['id']].append({'query_id': qid,
                    'stem': 'measure-' + qid + '-' + fingerprint(job['id'])[:12], 'query': job})
        def validate_plan_sample(entry, sample):
            qid = entry['query_id']
            if qid not in catalog_baselines:
                raise ValueError('No validated catalog baseline for this parameter')
            if not sample.get('complete') or sample.get('process_status') != 0 or len(sample.get('queries', [])) != 1:
                raise ValueError('Alternative execution failed or timed out; cost remains unknown')
            row = sample['queries'][0]
            if stable_signature(row) != stable_signature(catalog_baselines[qid]):
                raise ValueError('Complete alternative result rows/schema differ from baseline')
            return summarize_samples(record(qid, entry['query']['cypher'], row), context,
                                     min_samples=args.runs, min_warmup=args.warmup)['seconds']
        def pruning_progress(state, pid):
            dump(folder / 'plan-pruning-certificates.json', state.report())
            dump(folder / 'collection-progress.json', {'phase': 'fixed-plan-alternatives',
                'requested_instances': len(requested), 'validated_catalog_baselines': len(catalog_baselines),
                'last_plan': pid, 'dominated_plans': sum(state.dominated(p) for p in state.plans)})
        dump(folder / 'plan-pruning-certificates.json', pruner.report())
        measure_batches.update(measure_fixed_shared_plans(pruner, plan_entries,
            lambda entries: read_jobs(sandbox, entries), validate_plan_sample,
            batch_size=args.query_batch_size, progress=pruning_progress))
        dominated_plans = {pid for pid in pruner.plans if pruner.dominated(pid)}
    else:
        measure_batches = read_jobs(sandbox, [{'stem': 'measure-' + qid + '-' + fingerprint(job['id'])[:12], 'query': job}
            for qid in baselines for job in instance_jobs(qid)[1]]) if args.query_batch_size > 1 else {}
    for qid in baselines:
        eligible, jobs = instance_jobs(qid)
        # Independent process deadlines prevent one slow alternative consuming
        # the following parameters' measurement budget. Every result persists.
        raw = {'queries': [], 'process_status': []}
        for job in jobs:
            stem = 'measure-' + qid + '-' + fingerprint(job['id'])[:12]
            if job['id'] in dominated_plans and stem not in measure_batches:
                continue
            sample = (measure_batches[stem] if args.query_batch_size > 1 else
                batch(runner, sandbox, [job], folder, stem, runs=args.runs,
                      max_rows=args.max_rows, timeout=args.timeout_seconds))
            raw['queries'].extend(sample['queries'])
            raw['process_status'].append(sample['process_status'])
        measured = {r['id']: r for r in raw['queries'] if r['ok']}
        execution_errors = {r['id']: r.get('error', 'Execution failed') for r in raw['queries'] if not r['ok']}
        if 'baseline' not in measured:
            failures['measure:' + qid] = raw
            continue
        try:
            if stable_signature(baselines[qid]) != stable_signature(measured['baseline']):
                raise ValueError('Adding physical catalog changed baseline results')
        except ValueError as error:
            failures['measure:' + qid] = str(error)
            continue
        entry = {'baseline': record(qid, jobs[0]['cypher'], measured['baseline']), 'alternatives': []}
        text_by_id = {j['id']: j['cypher'] for j in jobs}
        for plan in eligible:
            # Remove the entire dominated fixed plan from priced alternatives,
            # including its observed prefix. Raw checkpoints retain the evidence.
            if plan['id'] in dominated_plans:
                continue
            if plan['id'] not in measured:
                failures['plan:' + qid + ':' + plan['id']] = execution_errors.get(plan['id'],
                    'Missing, timed out, or unsupported complete execution; process status: ' + str(raw['process_status']))
                continue
            item = record(qid, text_by_id[plan['id']], measured[plan['id']])
            try:
                if stable_signature(measured[plan['id']]) != stable_signature(measured['baseline']):
                    raise ValueError('Complete alternative result rows/schema differ from baseline')
            except ValueError as error:
                failures['plan:' + qid + ':' + plan['id']] = str(error)
                continue
            item.update({k: plan[k] for k in ('id', 'requires', 'explicit_views', 'read_use_count')})
            item.update(semantic_check='passed', proposal_semantic_check=plan.get('semantic_check'),
                        semantic_check_scope='Every collected warmup and timed complete-result signature equals baseline for this parameter instance')
            entry['alternatives'].append(item)
        measurements['queries'][qid] = entry
        dump(folder / 'measurements.json', measurements)
        dump(folder / 'collection-progress.json', {'phase': 'alternatives',
            'measured_instances': len(measurements['queries']), 'requested_instances': len(requested), 'last_query': qid})
    guard.verify(full=True)
    if snapshot(database) != before:
        raise RuntimeError('Original database changed during collection; context is invalid')
    if source_reference is not None:
        source_reference.verify(full=True)
    dump(folder / 'measurements.json', measurements)
    dump(folder / 'storage.json', storage)
    dump(folder / 'collection-failures.json', failures)
    result = build_runtime_profile(enum, measurements, storage, budget_bytes=args.budget_bytes,
                                   allow_partial_workload=args.allow_partial_workload)
    if pruner is not None:
        pruning_report = pruner.report()
        dump(folder / 'plan-pruning-certificates.json', pruning_report)
        result['report']['plan_cost_pruning'] = pruning_report
        result['cost_profile']['plan_cost_pruning'] = pruning_report
        evaluation = result['evaluation']
        evaluation['plan_cost_pruning'] = pruning_report
        evaluation['execution_policy_restriction'] = pruning_policy['execution_policy']
        evaluation['problem_scope'] = 'Parameter cost records for support alignment only; use shared_policy_problem before selection. Dominance certificates require the exact declared support and weights.'
        if evaluation.get('problem') is not None:
            evaluation['selector_problem'] = shared_policy_problem(evaluation['problem'], enum)
            dump(folder / 'shared-policy-problem.json', evaluation['selector_problem'])
        # Per-instance minima would silently assume a different, adaptive policy.
        evaluation.pop('singleton_scores', None)
        evaluation.pop('additivity_audit', None)
    result['report']['changes_database'] = True
    result['report']['collection'] = {
        'executes_database_queries': True, 'changes_original_database': False,
        'changes_isolated_copy': True, 'sandbox': str(sandbox),
        'semantic_preflight_sha256': context['semantic_preflight_sha256'],
        'materialized_candidates': len(source_rows), 'source_candidates_attempted': len(needed),
        'complete_query_proposals': len(prepared['pending_plans']),
        'physical_access_context': backend}
    if retry_policy is not None:
        result['report']['collection']['timeout_retry_policy'] = retry_policy
    if source_reference is not None:
        result['report']['collection']['source_baseline_reference'] = source_reference.identity
        result['report']['collection']['source_baseline_reference_instances'] = sum(
            row['status'] == 'reused' for row in source_reference.records.values())
    result['cost_profile']['runtime_validation']['measured_here'] = True
    for key, name in [('enumeration', 'supported-enumeration.json'), ('cost_profile', 'cost-profile.json'),
                      ('report', 'runtime-report.json'), ('evaluation', 'evaluation.json')]:
        dump(folder / name, result[key])
    print(json.dumps({'status': result['report']['status'], 'coverage': result['report']['coverage']}, indent=2))
    return 0 if result['report']['status'] == 'ready' else 2


if __name__ == '__main__':
    sys.exit(main())
