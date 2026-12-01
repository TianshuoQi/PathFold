"""Read-only runner batches with per-query progress deadlines and checkpoints.

The runner atomically publishes each completed query. If the current query
times out, completed predecessors are retained, that query becomes unknown,
and only the unstarted suffix is launched in a fresh process.
"""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import time

if __package__:
    from .statistics_collection_options import canonical_limits, job_fields
else:
    from statistics_collection_options import canonical_limits, job_fields


INDEX_REWRITE_POLICY = 'explicit_reads_without_implicit_fill_rewrite_v1'
IMPLICIT_INDEX_REWRITE_POLICY = 'original_queries_with_production_fill_rewrite_v1'
TIMEOUT_RETRY_POLICY = 'one_longer_attempt_for_timeout_only_v1'


def runner_environment(*, implicit_rewrite=False):
    """Keep undeclared coexisting FILL views out of explicit-plan timings.

    The production binder otherwise rewrites even the baseline using any FILL
    in the catalog. That gives supposedly zero-view plans free index benefits
    and invalidates the selector's physical dependency sets.

    The optional production mode uses the deployed catalog without a target
    allowlist. The caller supplies the original query text in that mode.
    """
    if not isinstance(implicit_rewrite, bool):
        raise ValueError('implicit_rewrite must be a boolean')
    environment = {**os.environ, 'NEUG_DISABLE_INDEX_REWRITE': '0' if implicit_rewrite else '1'}
    # Preparation is inside Query's timer. Inherited diagnostic serialization
    # and profiling must not silently change any measured request.
    for name in ('NEUG_INDEX_REWRITE_SEARCH_TRACE', 'NEUG_INDEX_REWRITE_PREPARE_PROFILE',
                 'NEUG_PROFILE_INDEX_REWRITE', 'NEUG_INDEX_REWRITE_PROFILE_LABEL',
                 'NEUG_ANCHORED_DIAGNOSTIC'):
        environment.pop(name, None)
    if implicit_rewrite:
        environment.pop('NEUG_INDEX_REWRITE_ALLOW_TARGETS', None)
    return environment


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def dump(path, value):
    temporary = path.with_name(path.name + '.tmp')
    temporary.write_text(json.dumps(value, indent=2, sort_keys=True) + '\n')
    temporary.replace(path)


def read_progress(path):
    try:
        value = json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        # Absence is not a runner publication and cannot attest a policy.
        # In particular NeugDB::Open finishes before the first atomic save.
        return None
    if not isinstance(value, dict):
        raise ValueError('Runner checkpoint must be a JSON object')
    return value


def validated_progress_rows(path, completed, group, options, *, final=False):
    """Accept only a policy-checked extension of an immutable query prefix."""
    raw = read_progress(path)
    if raw is None:
        # A transient unreadable publication must not erase validated rows.
        return completed
    for key, expected in options.items():
        actual = raw.get(key)
        try:
            matches = (isinstance(actual, dict) and set(actual) == set(expected)
                       and canonical_limits(actual) == expected)
        except ValueError:
            matches = False
        if not matches:
            prefix = 'Final runtime' if final else 'Runtime'
            raise ValueError(prefix + ' statistics collection policy differs from request')
    rows = raw.get('queries', [])
    if (not isinstance(rows, list) or len(rows) < len(completed) or len(rows) > len(group)
            or any(not isinstance(row, dict) or row.get('id') != group[i]['stem']
                   for i, row in enumerate(rows))
            or rows[:len(completed)] != completed):
        raise ValueError('Runner checkpoint is not the declared completed query prefix')
    return rows


def register_timeout_retry_policy(folder, timeout, retry_timeout_seconds=None, *, implicit_rewrite=False):
    """Append an immutable retry extension without changing original cache keys."""
    path = Path(folder) / 'retry-policy.json'
    if retry_timeout_seconds is None:
        if path.exists():
            raise ValueError('Existing timeout retry policy requires --retry-timeout-seconds')
        return None
    if retry_timeout_seconds <= timeout:
        raise ValueError('Retry timeout must be greater than the initial timeout')
    policy = {'policy': TIMEOUT_RETRY_POLICY, 'initial_timeout_seconds': timeout,
              'retry_timeout_seconds': retry_timeout_seconds, 'max_retry_attempts': 1,
              'eligible_process_status': 'timeout',
              'selection': 'Retry every timeout once; never retry completed or non-timeout failures'}
    # Preserve legacy default records, while a production-mode retry must never
    # be resumed as an explicit-plan experiment (or vice versa).
    if implicit_rewrite:
        policy['index_rewrite_policy'] = IMPLICIT_INDEX_REWRITE_POLICY
    if path.exists():
        if json.loads(path.read_text()) != policy:
            raise ValueError('Existing timeout retry policy differs; use a new output directory')
    else:
        dump(path, policy)
    return policy


def collect_read_jobs(runner, database, entries, folder, *, batch_size=1, runs=5, warmup=1,
                      max_rows=100000, timeout=180, guard=None, resume=False,
                      cache_context=None, poll_seconds=0.05, retry_timeout_seconds=None,
                      implicit_rewrite=False, statistics_collection_limits=None):
    """Return {entry.stem: the same one-query result shape as run_batch}.

    entries=[{'stem': unique checkpoint basename, 'query': runner query object}].
    Per-entry keys deliberately match run_batch's individual job cache format,
    so existing single-query observations can be reused when batching changes.
    Batch size affects collection overhead, never query timing definitions.

    implicit_rewrite=True enables normal production FILL matching and removes
    inherited target restrictions. It does not render or modify query text.
    The selected mode is part of every job and its checkpoint identity.
    """
    options = job_fields(statistics_collection_limits)
    if not isinstance(implicit_rewrite, bool):
        raise ValueError('implicit_rewrite must be a boolean')
    rewrite_policy = IMPLICIT_INDEX_REWRITE_POLICY if implicit_rewrite else INDEX_REWRITE_POLICY
    if batch_size < 1 or timeout <= 0 or poll_seconds <= 0:
        raise ValueError('Batch size, query deadline, and polling interval must be positive')
    if len({entry['stem'] for entry in entries}) != len(entries):
        raise ValueError('Read-only checkpoint stems must be unique')
    if any(entry['query'].get('online_commands') for entry in entries):
        raise ValueError('Read-only batching cannot execute mutable online pipeline stages')
    folder = Path(folder)
    retry_policy = register_timeout_retry_policy(folder, timeout, retry_timeout_seconds,
                                                implicit_rewrite=implicit_rewrite)
    pending, results, keys = [], {}, {}
    if guard:
        guard.verify()
    for entry in entries:
        stem = entry['stem']
        if Path(stem).name != stem:
            raise ValueError('Checkpoint stem must be a filename, not a path')
        job = {'database': str(database), 'queries': [entry['query']], 'commands': [],
               'runs': runs, 'warmup': warmup, 'max_rows': max_rows,
               'index_rewrite_policy': rewrite_policy, **options}
        keys[stem] = fingerprint([job, timeout, cache_context, guard.digest if guard else None])
        checkpoint = folder / (stem + '-checkpoint.json')
        if resume and cache_context is not None and checkpoint.is_file():
            cached = json.loads(checkpoint.read_text())
            if cached.get('key') != keys[stem]:
                raise ValueError('Measurement checkpoint inputs/context differ: ' + stem)
            results[stem] = {**cached['result'], 'checkpoint_reused': True}
        else:
            pending.append(entry)

    def save(entry, row, *, status, complete, batch_status):
        row = dict(row)
        row['id'] = entry['query']['id']
        result = {'complete': complete, 'queries': [row], 'process_status': status,
                  'batch_process_status': batch_status, 'collection_mode': 'per_query_deadline_batch', **options}
        results[entry['stem']] = result
        if cache_context is not None:
            dump(folder / (entry['stem'] + '-checkpoint.json'), {'key': keys[entry['stem']], 'result': result})
        # Individual artifacts remain compatible with source/profile consumers.
        dump(folder / (entry['stem'] + '-input.json'), {
            'database': str(database), 'queries': [entry['query']], 'commands': [],
            'runs': runs, 'warmup': warmup, 'max_rows': max_rows,
            'index_rewrite_policy': rewrite_policy, **options})
        dump(folder / (entry['stem'] + '-output.json'), result)
        dump(folder / 'read-batch-progress.json', {'completed_entries': len(results),
            'scheduled_entries': len(entries), 'last_stem': entry['stem'], 'last_status': status})

    while pending:
        group, pending = pending[:batch_size], pending[batch_size:]
        while group:
            if guard:
                guard.verify()
            stem = 'read-batch-' + fingerprint([entry['stem'] for entry in group])[:20]
            ip, op = folder / (stem + '-input.json'), folder / (stem + '-output.json')
            job = {'database': str(database), 'queries': [dict(entry['query'], id=entry['stem']) for entry in group],
                   'commands': [], 'runs': runs, 'warmup': warmup, 'max_rows': max_rows,
                   'index_rewrite_policy': rewrite_policy, **options}
            dump(ip, job)
            if op.exists():
                op.unlink()
            completed, last_progress, status = [], time.monotonic(), None
            with (folder / (stem + '.log')).open('w') as log:
                process = subprocess.Popen([str(runner), str(ip), str(op)], stdout=log,
                                           stderr=subprocess.STDOUT,
                                           env=runner_environment(implicit_rewrite=implicit_rewrite))
                while True:
                    try:
                        rows = validated_progress_rows(op, completed, group, options)
                    except ValueError:
                        process.kill()
                        process.wait()
                        raise
                    if len(rows) > len(completed):
                        if guard:
                            guard.verify()
                        for index in range(len(completed), len(rows)):
                            save(group[index], rows[index], status=0, complete=True, batch_status='running')
                        completed = rows
                        last_progress = time.monotonic()
                    code = process.poll()
                    if code is not None:
                        status = code
                        # poll can observe termination just after the final
                        # atomic output rename; read the last publication too.
                        completed = validated_progress_rows(op, completed, group, options, final=True)
                        break
                    if time.monotonic() - last_progress >= timeout:
                        process.kill()
                        process.wait()
                        status = 'timeout'
                        completed = validated_progress_rows(op, completed, group, options, final=True)
                        break
                    time.sleep(poll_seconds)
            if guard:
                guard.verify()
            if len(completed) > len(group) or any(row.get('id') != group[i]['stem'] for i, row in enumerate(completed)):
                raise ValueError('Runner final checkpoint has unexpected query identities')
            for entry, row in zip(group, completed):
                save(entry, row, status=0, complete=True, batch_status=status)
            suffix = group[len(completed):]
            if suffix:
                failed = suffix[0]
                save(failed, {'id': failed['query']['id'], 'ok': False, 'samples': [],
                    'error': ('Per-query deadline exceeded while no completion progress was published' if status == 'timeout'
                              else 'Runner exited before completing this query: ' + str(status))},
                     status=status, complete=False, batch_status=status)
                # Finish the initial schedule before the optional, fixed retry pass.
                group = suffix[1:]
            else:
                group = []
    if retry_policy is not None:
        retry_entries = [entry for entry in entries
                         if results[entry['stem']].get('process_status') == 'timeout']
        if retry_entries:
            retry_folder = folder / 'retries'
            retry_folder.mkdir(exist_ok=True)
            policy_hash = fingerprint(retry_policy)
            retry_context = fingerprint({'parent_cache_context': cache_context,
                'initial_timeout_seconds': timeout, 'retry_timeout_seconds': retry_timeout_seconds,
                'retry_policy_sha256': policy_hash})
            for entry in retry_entries:
                stem = entry['stem']
                initial = {key: value for key, value in results[stem].items()
                           if key != 'checkpoint_reused'}
                evidence = retry_folder / (stem + '-initial-failure.json')
                if evidence.exists():
                    if json.loads(evidence.read_text()) != initial:
                        raise ValueError('Original timeout evidence changed: ' + stem)
                else:
                    dump(evidence, initial)
            # Recursive invocation has no retry policy: exactly one extra attempt.
            retried = collect_read_jobs(runner, database, retry_entries, retry_folder,
                batch_size=batch_size, runs=runs, warmup=warmup, max_rows=max_rows,
                timeout=retry_timeout_seconds, guard=guard, resume=resume,
                cache_context=retry_context, poll_seconds=poll_seconds,
                implicit_rewrite=implicit_rewrite, statistics_collection_limits=statistics_collection_limits)
            for entry in retry_entries:
                stem = entry['stem']
                provenance = {'policy': TIMEOUT_RETRY_POLICY, 'policy_sha256': policy_hash,
                    'attempt': 1, 'initial_timeout_seconds': timeout,
                    'retry_timeout_seconds': retry_timeout_seconds,
                    'initial_process_status': 'timeout',
                    'initial_evidence': str((retry_folder / (stem + '-initial-failure.json')).resolve()),
                    'retry_checkpoint': str((retry_folder / (stem + '-checkpoint.json')).resolve())}
                result = {**retried[stem], 'retry_provenance': provenance,
                    'queries': [{**row, 'retry_provenance': provenance}
                                for row in retried[stem].get('queries', [])]}
                dump(retry_folder / (stem + '-retry-result.json'), result)
                # The initial checkpoint/output stay intact, including failures.
                results[stem] = result
    return results
