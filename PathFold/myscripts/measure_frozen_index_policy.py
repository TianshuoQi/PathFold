#!/usr/bin/env python3
"""Build and measure an explicit frozen policy; never select or reselect plans.

Policy v1 contains selected IDs, per-ID native build commands, an explicit
topological build_order, optional baseline/selected schema commands, and bound
requests. Each request has id/shared_query_id/weight and baseline/selected jobs
with cypher, optional online_commands, requires and complete-request evidence.
Only owned clones may execute setup or online writes. The original is read-only.
"""
import argparse
import copy
from fractions import Fraction
import hashlib
import json
from pathlib import Path
import sys

if __package__:
    from . import measure_index_runtime as runtime
    from .index_runtime_batches import collect_read_jobs, INDEX_REWRITE_POLICY
    from .rewrite_index_query import render_query, tokens
else:
    import measure_index_runtime as runtime
    from index_runtime_batches import collect_read_jobs, INDEX_REWRITE_POLICY
    from rewrite_index_query import render_query, tokens

FORMAT = 'frozen_index_policy_v1'
dump, fingerprint = runtime.dump, runtime.fingerprint


def read(path):
    return json.loads(Path(path).read_text())


def file_hash(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def commands(values, name):
    if not isinstance(values, (list, tuple)) or any(not isinstance(x, str) or not x.strip() for x in values):
        raise ValueError(name + ' must be explicit Cypher strings')
    return list(values)


def normalize_job(job, name):
    if not isinstance(job, dict) or not isinstance(job.get('cypher'), str) or not job['cypher'].strip():
        raise ValueError(name + ' requires a complete bound Cypher query')
    out = copy.deepcopy(job)
    out['online_commands'] = commands(out.get('online_commands', []), name + '.online_commands')
    out['requires'] = list(out.get('requires', []))
    if any(t['kind'] == 'parameter' for text in [out['cypher'], *out['online_commands']] for t in tokens(text)):
        raise ValueError(name + ' still contains runtime placeholders; bind parameters before freezing')
    ordered = runtime.ordered_result(out['cypher'])
    if 'ordered' in out and out['ordered'] != ordered:
        raise ValueError(name + ' ordered flag contradicts its complete query')
    out['ordered'] = ordered
    if out['online_commands'] and out.get('pipeline_contract') != 'full_request':
        raise ValueError(name + ' online writes require pipeline_contract=full_request')
    return out


def compile_policy(selected, builds, requests, *, build_order=None,
                   baseline_schema_commands=(), selected_schema_commands=(),
                   budget_bytes=None, metadata=None):
    """Freeze supplied decisions and texts, with no cost lookup or optimizer."""
    selected = list(selected)
    if any(not isinstance(cid, str) or not cid for cid in selected) or len(set(selected)) != len(selected):
        raise ValueError('selected must contain unique explicit candidate IDs')
    if any(cid not in builds for cid in selected):
        raise ValueError('Selected candidate lacks its physical build commands')
    physical = {}
    for cid in selected:
        value = copy.deepcopy(builds[cid])
        value['commands'] = commands(value.get('commands', []), cid + '.commands')
        if not value['commands']:
            raise ValueError('Selected physical build cannot be empty: ' + cid)
        if any(t['kind'] == 'parameter' for text in value['commands'] for t in tokens(text)):
            raise ValueError('Runtime parameters cannot enter index builds: ' + cid)
        value['requires'] = list(value.get('requires', value.get('build_dependencies', [])))
        if not set(value['requires']) <= set(selected):
            raise ValueError('Selected build dependency is missing: ' + cid)
        physical[cid] = value
    order = list(build_order) if build_order is not None else []
    if build_order is None:
        remaining = set(selected)
        while remaining:
            ready = sorted(cid for cid in remaining if set(physical[cid]['requires']) <= set(order))
            if not ready:
                raise ValueError('Cyclic selected build dependencies')
            order.extend(ready); remaining.difference_update(ready)
    if len(order) != len(selected) or set(order) != set(selected):
        raise ValueError('build_order must contain every selected ID exactly once')
    built = set()
    for cid in order:
        if not set(physical[cid]['requires']) <= built:
            raise ValueError('build_order violates a physical dependency')
        built.add(cid)
    frozen, seen = [], set()
    for request in requests:
        row = copy.deepcopy(request)
        if not isinstance(row.get('id'), str) or not row['id'] or row['id'] in seen:
            raise ValueError('Requests need unique explicit IDs')
        seen.add(row['id'])
        row['weight'] = str(Fraction(str(row.get('weight', '1'))))
        if Fraction(row['weight']) < 0:
            raise ValueError('Request weight must be nonnegative')
        row['baseline'] = normalize_job(row.get('baseline'), row['id'] + '.baseline')
        row['selected'] = normalize_job(row.get('selected'), row['id'] + '.selected')
        if row['baseline']['requires']:
            raise ValueError('Original baseline may not require selected indexes')
        if not set(row['selected']['requires']) <= set(selected):
            raise ValueError('Frozen complete query requires an unselected candidate')
        if row['baseline']['ordered'] != row['selected']['ordered']:
            raise ValueError('Frozen policy changes the output ordering contract')
        frozen.append(row)
    if not frozen:
        raise ValueError('A frozen policy requires explicit request instances')
    if budget_bytes is not None and (isinstance(budget_bytes, bool) or int(budget_bytes) != budget_bytes or budget_bytes < 0):
        raise ValueError('budget_bytes must be a nonnegative integer')
    baseline_schema = commands(baseline_schema_commands, 'baseline_schema_commands')
    selected_schema = commands(selected_schema_commands, 'selected_schema_commands')
    if not set(selected_schema) <= set(baseline_schema):
        raise ValueError('Uncharged selected scratch schema must belong to the original request schema')
    return {'format': FORMAT, 'selected': selected, 'builds': physical, 'build_order': order,
            'requests': frozen, 'baseline_schema_commands': baseline_schema,
            'selected_schema_commands': selected_schema,
            'budget_bytes': budget_bytes, 'metadata': copy.deepcopy(metadata or {})}


def validate_policy(policy):
    if policy.get('format') != FORMAT:
        raise ValueError('Expected ' + FORMAT)
    normalized = compile_policy(policy['selected'], policy['builds'], policy['requests'],
        build_order=policy.get('build_order'), baseline_schema_commands=policy.get('baseline_schema_commands', []),
        selected_schema_commands=policy.get('selected_schema_commands', []),
        budget_bytes=policy.get('budget_bytes'), metadata=policy.get('metadata'))
    out = copy.deepcopy(policy)
    out.update(normalized)
    return out


def build_contract(policy):
    return {'selected': policy['selected'], 'build_order': policy['build_order'],
            'commands': {cid: policy['builds'][cid]['commands'] for cid in policy['selected']},
            'schema_commands': policy['selected_schema_commands']}


def runner_job(request, side, *, columns=None):
    job = request[side]
    text = job['cypher']
    if columns is not None:
        result = render_query(text, [], {}, {}, output_columns=columns)
        if result['status'] != 'rewritten':
            raise ValueError('Cannot preserve original public columns: ' + result.get('reason', ''))
        text = result['cypher']
    return {'id': request['id'], 'cypher': text, 'online_commands': job['online_commands'],
            'ordered': job['ordered'], 'export_rows': True}


def sample(raw, identifier, job=None):
    if raw.get('complete') is not True or raw.get('process_status') != 0:
        raise ValueError('Incomplete execution: ' + str(raw.get('process_status')))
    rows = raw.get('queries', [])
    if len(rows) != 1 or rows[0].get('id') != identifier or rows[0].get('ok') is not True:
        raise ValueError('Complete query failed: ' + str(rows))
    row = rows[0]
    if job and job.get('online_commands'):
        expected = hashlib.sha256(json.dumps(job['online_commands'], ensure_ascii=False,
                                             separators=(',', ':')).encode()).hexdigest()
        if row.get('online_commands_sha256') != expected or row.get('cost_scope') != 'sequential_complete_request':
            raise ValueError('Runner receipt does not certify the exact complete online request')
    signature = runtime.stable_signature(row)
    samples = row['samples']
    columns, types, values = row.get('columns'), row.get('types'), row.get('rows')
    if (not isinstance(columns, list) or not all(isinstance(c, str) for c in columns) or
            not isinstance(types, list) or len(types) != len(columns) or
            not isinstance(values, list) or any(not isinstance(v, list) or len(v) != len(columns) for v in values) or
            isinstance(signature[0], bool) or not isinstance(signature[0], int) or signature[0] < 0 or
            any(not isinstance(h, str) or len(h) != 64 or any(c not in '0123456789abcdef' for c in h) for h in signature[1:])):
        raise ValueError('Malformed complete typed result evidence')
    if len(samples) != 1 or samples[0].get('phase') != 'timed' or len(row.get('rows', [])) != signature[0]:
        raise ValueError('Expected exactly one timed sample and all exported result rows')
    elapsed = Fraction(str(samples[0]['elapsed_ms'])) / 1000
    if elapsed < 0:
        raise ValueError('Negative execution time')
    return row, signature, elapsed


def compare_results(baseline, selected, identifier, ordered, baseline_job=None, selected_job=None):
    a, sa, ta = sample(baseline, identifier, baseline_job)
    b, sb, tb = sample(selected, identifier, selected_job)
    canonical = lambda rows: rows if ordered else sorted(rows, key=lambda x: json.dumps(x, sort_keys=True))
    checks = {'typed_signature': sa == sb, 'columns': a.get('columns') == b.get('columns'),
              'types': a.get('types') == b.get('types'), 'all_rows': canonical(a['rows']) == canonical(b['rows'])}
    if not all(checks.values()):
        raise ValueError('Frozen complete request changed results: ' + json.dumps(checks))
    return {'status': 'measured', 'baseline_seconds': str(ta), 'selected_seconds': str(tb),
            'row_count': sa[0], 'checks': checks, 'baseline_signature': sa,
            'request_result_equivalence': 'passed_for_this_parameter_instance',
            'full_domain_materialization_equivalence': 'not_established_by_query_result_comparison'}


def verify_owned(path, source):
    path, source = Path(path).resolve(), Path(source).resolve()
    marker = path / '.index-runtime-sandbox'
    if path == source or not marker.is_file() or Path(read(marker)['source']).resolve() != source:
        raise ValueError('Deployment must be an owned clone of the declared original source')


def verify_deployment_reference(folder, policy, source, engine, source_hash):
    """Read-only acceptance of our certificate or root's original-17 build."""
    folder = Path(folder).resolve()
    contract = build_contract(policy)
    own = folder / 'deployment.json'
    proofs = []
    if own.exists():
        record = read(own)
        if (record.get('complete') is not True or record['engine'] != engine or record['source_fingerprint'] != source_hash
                or record['build_contract'] != contract or Path(record['source']).resolve() != Path(source).resolve()):
            raise ValueError('Completed deployment proof does not match this exact selected build')
        sandbox = Path(record['sandbox'])
        if read_snapshot(sandbox) != record['snapshot']:
            raise ValueError('Completed deployment snapshot changed')
        for name, expected in record.get('proof_files', {}).items():
            if file_hash(folder / name) != expected:
                raise ValueError('Deployment build evidence changed: ' + name)
        proofs = [own] + [folder / name for name in record.get('proof_files', {})]
    else:
        status = read(folder / 'status.json')
        if (status.get('status') != 'built_not_semantically_qualified' or status.get('source_unchanged') is not True or
                status.get('engine_digest') != engine or Path(status['source']).resolve() != Path(source).resolve() or
                status.get('built') != policy['build_order'] or policy['selected_schema_commands']):
            raise ValueError('External exact build is incomplete, different, or needs unbuilt schema fields')
        sandbox = Path(status['sandbox'])
        before = read(folder / 'source-snapshot-before.json')
        completed = read(folder / 'completed-sandbox-snapshot.json')
        if fingerprint(before) != source_hash or read_snapshot(sandbox) != completed:
            raise ValueError('External build source/sandbox snapshot differs')
        proofs = [folder / name for name in ('status.json', 'source-snapshot-before.json', 'completed-sandbox-snapshot.json', 'normalized-allocation.json')]
        for cid in policy['build_order']:
            ip, op = folder / ('build-' + cid + '-input.json'), folder / ('build-' + cid + '-output.json')
            inp, out = read(ip), read(op)
            evidence = status['build_results'][cid]
            if (inp['commands'] != policy['builds'][cid]['commands'] or inp.get('queries') != [] or
                    Path(inp['database']).resolve() != sandbox.resolve() or out.get('complete') is not True or
                    evidence.get('complete') is not True or evidence.get('process_status') != 0):
                raise ValueError('External physical build command/result mismatch: ' + cid)
            proofs.extend([ip, op])
        record = {'complete': True, 'source': str(source), 'source_fingerprint': source_hash,
                  'engine': engine, 'sandbox': str(sandbox), 'build_contract': contract, 'snapshot': completed,
                  'allocation_growth': runtime.allocation_growth(read(folder / 'normalized-allocation.json'), runtime.allocation_snapshot(sandbox)),
                  'external_format': 'frozen_original_manual_17_build'}
    verify_owned(sandbox, source)
    identity = {'directory': str(folder), 'files': {str(path.relative_to(folder)): file_hash(path) for path in proofs}}
    return sandbox, record, identity


def read_snapshot(path):
    return [list(row) for row in runtime.snapshot(Path(path))]


def create_deployment(policy, source, folder, runner, guard, timeout, source_hash):
    sandbox = folder / 'sandbox-db'
    runtime.clone_owned_database(source, sandbox, {'frozen_policy': fingerprint(policy)})
    runtime.normalize_owned_clone(runner, sandbox, folder, guard=guard, timeout=timeout)
    normalized = runtime.allocation_snapshot(sandbox)
    dump(folder / 'normalized-allocation.json', normalized)
    proof_files = ['normalized-allocation.json', 'baseline-normalization.json']
    if policy['selected_schema_commands']:
        raw = runtime.run_batch(runner, sandbox, [], folder, 'selected-schema', commands=policy['selected_schema_commands'],
                                runs=1, warmup=0, timeout=timeout, guard=guard)
        dump(folder / 'selected-schema-result.json', raw)
        if raw.get('complete') is not True or raw.get('process_status') != 0:
            raise RuntimeError('Original request scratch schema setup failed')
        proof_files.extend(['selected-schema-input.json', 'selected-schema-output.json', 'selected-schema-result.json'])
    before = runtime.allocation_snapshot(sandbox)
    dump(folder / 'post-scratch-allocation.json', before)
    proof_files.append('post-scratch-allocation.json')
    commands_by_step = [('build-' + fingerprint(cid)[:20], policy['builds'][cid]['commands']) for cid in policy['build_order']]
    for stem, texts in commands_by_step:
        if not texts:
            continue
        raw = runtime.run_batch(runner, sandbox, [], folder, stem, commands=texts, runs=1, warmup=0, timeout=timeout, guard=guard)
        dump(folder / (stem + '-result.json'), raw)
        if raw.get('complete') is not True or raw.get('process_status') != 0:
            raise RuntimeError('Selected build failed; partial clone cannot be reused: ' + stem)
        proof_files.extend([stem + '-input.json', stem + '-output.json', stem + '-result.json'])
    record = {'complete': True, 'source': str(source), 'source_fingerprint': source_hash,
              'engine': guard.digest, 'sandbox': str(sandbox.resolve()), 'build_contract': build_contract(policy),
              'snapshot': read_snapshot(sandbox), 'allocation_growth': runtime.allocation_growth(before, runtime.allocation_snapshot(sandbox)),
              'original_request_scratch_growth': runtime.allocation_growth(normalized, before),
              'storage_policy': runtime.STORAGE_BASELINE,
              'proof_files': {name: file_hash(folder / name) for name in proof_files}}
    dump(folder / 'deployment.json', record)
    return sandbox, record


def needs_weight_qualification(request):
    return bool(request['baseline']['online_commands']) and request['baseline']['online_commands'] != request['selected']['online_commands']


def load_weight_qualification(policy, deployment, session, folder, supplied_path=None):
    required = {r.get('shared_query_id', r['id']) for r in policy['requests'] if needs_weight_qualification(r)}
    provenance = policy.get('metadata', {}).get('weight_qualification', policy.get('weight_qualification', {}))
    path = supplied_path or provenance.get('report_path')
    identity_path = folder / 'weight-qualification.json'
    if not required:
        return set(), {'status': 'not_required', 'required_shared_queries': []}
    if not path:
        if identity_path.exists():
            raise ValueError('Previously admitted weight qualification must not be omitted on resume')
        return set(), {'status': 'missing', 'required_shared_queries': sorted(required)}
    # The audit CLI imports this module's pure policy functions; import lazily.
    if __package__:
        from .audit_frozen_automatic_weights import validate_frozen_weight_qualification
    else:
        from audit_frozen_automatic_weights import validate_frozen_weight_qualification
    path = Path(path).resolve()
    qualified = set(validate_frozen_weight_qualification(path, policy, deployment,
                    session['engine'], session['source_fingerprint']))
    if not qualified <= required:
        raise ValueError('Weight qualification returned unrelated shared queries')
    identity = {'path': str(path), 'sha256': file_hash(path), 'qualified_shared_queries': sorted(qualified),
                'required_shared_queries': sorted(required)}
    if identity_path.exists() and read(identity_path) != identity:
        raise ValueError('Immutable weight qualification identity changed')
    if not identity_path.exists():
        dump(identity_path, identity)
    return qualified, {'status': 'passed' if required <= qualified else 'incomplete', **identity}


def report(policy, outcomes, storage, qualified_shared_queries=(), qualification=None):
    known = [r for r in policy['requests'] if outcomes.get(r['id'], {}).get('status') == 'measured']
    qualified = [r for r in known if not needs_weight_qualification(r) or
                 r.get('shared_query_id', r['id']) in set(qualified_shared_queries)]
    total_weight = sum((Fraction(r['weight']) for r in policy['requests']), Fraction())
    covered = sum((Fraction(r['weight']) for r in known), Fraction())
    base = sum((Fraction(r['weight']) * Fraction(outcomes[r['id']]['baseline_seconds']) for r in known), Fraction())
    selected = sum((Fraction(r['weight']) * Fraction(outcomes[r['id']]['selected_seconds']) for r in known), Fraction())
    qualified_base = sum((Fraction(r['weight']) * Fraction(outcomes[r['id']]['baseline_seconds']) for r in qualified), Fraction())
    qualified_selected = sum((Fraction(r['weight']) * Fraction(outcomes[r['id']]['selected_seconds']) for r in qualified), Fraction())
    complete = len(known) == len(policy['requests'])
    budget = policy['budget_bytes']
    feasible = budget is None or storage <= budget
    return {'status': 'complete' if complete else 'partial_or_unknown', 'selected': policy['selected'],
            'requested_instances': len(policy['requests']), 'measured_instances': len(known),
            'unknown_instances': [r['id'] for r in policy['requests'] if r['id'] in outcomes and outcomes[r['id']]['status'] != 'measured'],
            'pending_instances': [r['id'] for r in policy['requests'] if r['id'] not in outcomes],
            'total_weight': str(total_weight), 'measured_weight': str(covered),
            'measured_weighted_baseline_seconds': str(base), 'measured_weighted_selected_seconds': str(selected),
            'qualified_measured_instances': len(qualified),
            'unqualified_measured_instances': [r['id'] for r in known if r not in qualified],
            'qualified_complete_workload': len(qualified) == len(policy['requests']),
            'qualified_measured_weight': str(sum((Fraction(r['weight']) for r in qualified), Fraction())),
            'qualified_weighted_baseline_seconds': str(qualified_base), 'qualified_weighted_selected_seconds': str(qualified_selected),
            'weight_qualification': qualification or {'status': 'not_supplied'},
            'full_workload_speedup': str(base / selected) if len(qualified) == len(policy['requests']) and feasible and selected > 0 else None,
            'partial_support_speedup': str(qualified_base / qualified_selected) if qualified_selected > 0 else None,
            'observed_partial_support_speedup_before_weight_qualification': str(base / selected) if selected > 0 else None,
            'storage_bytes': storage, 'budget_bytes': budget, 'budget_feasible': feasible,
            'storage_method': 'Positive per-file allocated growth after normalized empty clone and original-request scratch schema; scratch reported separately, no model-based metadata allowance',
            'objective_scope': 'Weighted complete-request service time, not concurrent arrival throughput',
            'unknown_costs_imputed': False, 'plans_reselected': False,
            'pipeline_materialization_note': 'Matching complete request outputs does not establish full-domain presence/value correctness'}


def baseline_contract(policy, session):
    return {'engine': session['engine'], 'source_fingerprint': session['source_fingerprint'],
            'source': session['source'], 'schema_commands': policy['baseline_schema_commands'],
            'protocol': {k: session[k] for k in ('runs', 'warmup', 'retry_attempts', 'query_batch_size',
                                               'timeout_seconds', 'max_rows', 'index_rewrite_policy')},
            'requests': [runner_job(r, 'baseline') for r in policy['requests']]}


def referenced_baseline(directory, contract, request):
    """A pilot may publish some immutable certificates and append others later."""
    directory = Path(directory).resolve()
    cp = directory / 'baseline-contract.json'
    if not cp.is_file() or read(cp) != contract:
        raise ValueError('Baseline reference full request/schema/resource contract differs')
    certificate = directory / 'baseline-certificates' / (fingerprint(request['id'])[:24] + '.json')
    if not certificate.is_file():
        return None
    proof = read(certificate)
    if proof.get('contract_sha256') != fingerprint(contract) or proof.get('request_id') != request['id']:
        raise ValueError('Baseline certificate belongs to another request contract')
    for key in ('record', 'completion'):
        relative = Path(proof[key]['path'])
        if relative.is_absolute() or '..' in relative.parts:
            raise ValueError('Baseline certificate path escapes its directory')
        path = directory / relative
        if file_hash(path) != proof[key]['sha256']:
            raise ValueError('Immutable baseline evidence changed: ' + key)
    completion = read(directory / proof['completion']['path'])
    if (completion.get('source_unchanged') is not True or completion.get('engine_verified') is not True or
            completion.get('engine') != contract['engine'] or
            completion.get('source_fingerprint') != contract['source_fingerprint'] or
            completion.get('contract_sha256') != fingerprint(contract) or
            completion.get('baseline_record_hashes', {}).get(request['id']) != proof['record']['sha256']):
        raise ValueError('Baseline certificate lacks completed immutable-source verification')
    wrapper = read(directory / proof['record']['path'])
    if wrapper['job'] != runner_job(request, 'baseline'):
        raise ValueError('Referenced baseline actual full request differs')
    sample(wrapper['result'], request['id'], wrapper['job'])
    return wrapper['result'], {'directory': str(directory), 'certificate': str(certificate),
                              'certificate_sha256': file_hash(certificate), 'contract_sha256': fingerprint(contract)}


def measure_requests(policy, session, source, source_before, sandbox, deployment, folder, runner, guard, args):
    records = folder / 'records'; records.mkdir(exist_ok=True)
    certificates = folder / 'baseline-certificates'; certificates.mkdir(exist_ok=True)
    commits = folder / 'completed-runs'; commits.mkdir(exist_ok=True)
    qualified_shared, qualification = load_weight_qualification(policy, deployment, session, folder, args.weight_qualification_report)
    contract = baseline_contract(policy, session)
    contract_path = folder / 'baseline-contract.json'
    if contract_path.exists() and read(contract_path) != contract:
        raise ValueError('Frozen baseline collection contract changed')
    if not contract_path.exists():
        dump(contract_path, contract)
    reference_path = folder / 'baseline-reference.json'
    reference_identity = {'directory': str(Path(args.baseline_reference).resolve()),
                          'contract_sha256': fingerprint(contract)} if args.baseline_reference else None
    if reference_path.exists() and read(reference_path) != reference_identity:
        raise ValueError('Frozen baseline reference identity changed or was omitted on resume')
    if reference_identity is not None and not reference_path.exists():
        dump(reference_path, reference_identity)
    if args.baseline_reference:
        if read(Path(args.baseline_reference) / 'baseline-contract.json') != contract:
            raise ValueError('Baseline reference does not cover the same full workload and protocol')
    outcomes = read(folder / 'measurements.json') if (folder / 'measurements.json').exists() else {}
    requested = [r for r in policy['requests'] if not args.request_id or r['id'] in set(args.request_id)]
    if args.limit_requests is not None:
        requested = requested[:args.limit_requests]
    baseline_db = None
    state_path = folder / 'measurement-state.json'
    if state_path.exists():
        state = read(state_path)
        if state.get('baseline_database'):
            baseline_db = Path(state['baseline_database'])
            if read_snapshot(baseline_db) != state['baseline_snapshot']:
                raise ValueError('Resumed baseline clone changed since its last completed attempt')
    pending_certificates = {}
    reference_uses = read(folder / 'baseline-reference-uses.json') if (folder / 'baseline-reference-uses.json').exists() else {}

    def save_state():
        state = {'sandbox_snapshot': read_snapshot(sandbox), 'policy_sha256': fingerprint(policy)}
        if baseline_db is not None:
            state.update(baseline_database=str(baseline_db), baseline_snapshot=read_snapshot(baseline_db))
        dump(state_path, state)

    def ensure_baseline_database():
        nonlocal baseline_db
        if baseline_db is not None:
            return baseline_db
        if not policy['selected'] and policy['baseline_schema_commands'] == policy['selected_schema_commands']:
            baseline_db = sandbox
        else:
            baseline_db = folder / 'baseline-db'
            support = folder / 'baseline-setup'; support.mkdir(exist_ok=True)
            if baseline_db.exists():
                raise ValueError('Incomplete baseline setup must not be silently replayed')
            runtime.clone_owned_database(source, baseline_db, {'baseline_contract': fingerprint(contract)})
            runtime.normalize_owned_clone(runner, baseline_db, support, guard=guard, timeout=args.build_timeout_seconds)
            if policy['baseline_schema_commands']:
                raw = runtime.run_batch(runner, baseline_db, [], support, 'schema', commands=policy['baseline_schema_commands'],
                    runs=1, warmup=0, timeout=args.build_timeout_seconds, guard=guard)
                dump(support / 'schema-result.json', raw)
                if raw.get('complete') is not True or raw.get('process_status') != 0:
                    raise RuntimeError('Original request schema setup failed')
        save_state()
        return baseline_db

    def path_for(side, identifier):
        return records / (side + '-' + fingerprint(identifier)[:24] + '.json')

    def cached(side, request, job):
        path = path_for(side, request['id'])
        if not path.exists():
            return None
        wrapper = read(path)
        if wrapper['job'] != job or wrapper['session_sha256'] != fingerprint(session):
            raise ValueError('Immutable request attempt differs from this session')
        return wrapper['result']

    def store(side, request, job, raw, provenance=None):
        path = path_for(side, request['id'])
        wrapper = {'job': job, 'session_sha256': fingerprint(session), 'result': raw,
                   'provenance': provenance or {'kind': 'executed_in_this_session'}}
        if path.exists():
            if read(path) != wrapper:
                raise ValueError('An existing single attempt may not be replaced')
        else:
            dump(path, wrapper)
        if side == 'baseline':
            try:
                sample(raw, request['id'], job)
                pending_certificates[request['id']] = path
            except ValueError:
                pass

    def execute(side, todo, database):
        """Read batches checkpoint per query; mutable requests have one attempt."""
        if not todo:
            return {}
        read_entries, writes, by_stem, collected = [], [], {}, {}
        for request, job in todo:
            stem = side + '-' + fingerprint(request['id'])[:24]
            by_stem[stem] = (request, job)
            if job['online_commands']:
                writes.append((stem, request, job))
            else:
                intent = folder / (stem + '-read-attempt.json')
                identity = {'job_sha256': fingerprint(job), 'session_sha256': fingerprint(session),
                            'database': str(database),
                            'policy': 'one attempt; absent completion evidence is unknown, never implicitly replayed'}
                if intent.exists() and read(intent) != identity:
                    raise ValueError('Read request attempt identity changed')
                if intent.exists() and not (folder / (stem + '-checkpoint.json')).is_file():
                    collected[stem] = {'complete': False, 'process_status': 'interrupted_or_unverified_read_attempt', 'queries': []}
                else:
                    if not intent.exists():
                        dump(intent, identity)
                    read_entries.append({'stem': stem, 'query': job})
        collected.update(collect_read_jobs(runner, database, read_entries, folder,
            batch_size=args.query_batch_size, runs=1, warmup=0, max_rows=args.max_rows,
            timeout=args.timeout_seconds, guard=guard, resume=True,
            cache_context=fingerprint(session)) if read_entries else {})
        for stem, raw in collected.items():
            request, job = by_stem[stem]
            store(side, request, job, raw)
        for stem, request, job in writes:
            verify_owned(database, source)
            intent = folder / (stem + '-mutable-attempt.json')
            if intent.exists():
                raw = {'complete': False, 'process_status': 'interrupted_or_unverified_mutable_attempt', 'queries': []}
            else:
                dump(intent, {'job_sha256': fingerprint(job), 'session_sha256': fingerprint(session),
                              'policy': 'one attempt; a started request is never replayed implicitly'})
                raw = runtime.run_batch(runner, database, [job], folder, stem,
                    runs=1, warmup=0, max_rows=args.max_rows, timeout=args.timeout_seconds, guard=guard)
            store(side, request, job, raw)
            collected[stem] = raw
            save_state()
        save_state()
        return {by_stem[stem][0]['id']: raw for stem, raw in collected.items()}

    storage = deployment['allocation_growth']['allocated_file_growth_bytes']
    for offset in range(0, len(requested), args.query_batch_size):
        chunk = [r for r in requested[offset:offset + args.query_batch_size]
                 if r['id'] not in outcomes or outcomes[r['id']].get('baseline_reference_missing')]
        for request in chunk:
            outcomes.pop(request['id'], None)
        base_raw, base_reads, base_writes = {}, [], []
        for request in chunk:
            job = runner_job(request, 'baseline')
            old = cached('baseline', request, job)
            if old is not None:
                base_raw[request['id']] = old
                try:
                    sample(old, request['id'], job); pending_certificates[request['id']] = path_for('baseline', request['id'])
                except ValueError:
                    pass
                continue
            reference = referenced_baseline(args.baseline_reference, contract, request) if args.baseline_reference else None
            if reference is not None:
                old, provenance = reference
                store('baseline', request, job, old, provenance)
                reference_uses[request['id']] = provenance
                base_raw[request['id']] = old
            elif args.baseline_reference:
                outcomes[request['id']] = {'status': 'unknown', 'reason': 'Referenced baseline has no qualified completion certificate; no fallback execution',
                    'baseline_reference_missing': True, 'baseline_seconds': None, 'selected_seconds': None}
            elif job['online_commands']:
                base_writes.append((request, job))
            else:
                base_reads.append((request, job))
        base_raw.update(execute('baseline', base_reads, source))
        if base_writes:
            base_raw.update(execute('baseline', base_writes, ensure_baseline_database()))
        selected_raw, selected_reads, selected_writes = {}, [], []
        execution_texts = {}
        for request in chunk:
            iid = request['id']
            if iid in outcomes:
                continue
            try:
                original, _, _ = sample(base_raw[iid], iid, request['baseline'])
                base_job, frozen_job = runner_job(request, 'baseline'), runner_job(request, 'selected')
                if (not policy['selected'] and base_job == frozen_job and
                        policy['baseline_schema_commands'] == policy['selected_schema_commands']):
                    selected_raw[iid] = base_raw[iid]
                    execution_texts[iid] = {'baseline0_same_request_executed_once': True, 'cypher': base_job['cypher']}
                    continue
                job = runner_job(request, 'selected', columns=original['columns'])
                execution_texts[iid] = {'cypher': job['cypher'], 'online_commands': job['online_commands'],
                                       'column_restoration': original['columns']}
                old = cached('selected', request, job)
                if old is not None:
                    selected_raw[iid] = old
                elif job['online_commands']:
                    selected_writes.append((request, job))
                else:
                    selected_reads.append((request, job))
            except (ValueError, KeyError) as error:
                outcomes[iid] = {'status': 'unknown', 'reason': str(error), 'baseline_seconds': None, 'selected_seconds': None}
        selected_raw.update(execute('selected', selected_reads, sandbox))
        selected_raw.update(execute('selected', selected_writes, sandbox))
        for request in chunk:
            iid = request['id']
            if iid not in outcomes:
                try:
                    outcomes[iid] = {**compare_results(base_raw[iid], selected_raw[iid], iid, request['baseline']['ordered'], request['baseline'], request['selected']),
                                     'actual_execution': execution_texts[iid]}
                except (ValueError, KeyError) as error:
                    outcomes[iid] = {'status': 'unknown', 'reason': str(error), 'baseline_seconds': None, 'selected_seconds': None}
            print(json.dumps({'request_id': iid, 'status': outcomes[iid]['status'],
                              'row_count': outcomes[iid].get('row_count'),
                              'reason': outcomes[iid].get('reason')}), flush=True)
        if runtime.snapshot(source) != source_before:
            raise RuntimeError('Original database changed during frozen request collection')
        guard.verify()
        save_state()
        dump(folder / 'measurements.json', outcomes)
        dump(folder / 'report.json', report(policy, outcomes, storage, qualified_shared, qualification))
        dump(folder / 'baseline-reference-uses.json', reference_uses)
    guard.verify(full=True)
    if runtime.snapshot(source) != source_before:
        raise RuntimeError('Original source changed during collection')
    save_state()
    commit_name = fingerprint([sorted(pending_certificates), {iid: file_hash(path) for iid, path in pending_certificates.items()}])[:24] + '.json'
    commit_path = commits / commit_name
    commit = {'source_unchanged': True, 'engine_verified': True, 'engine': guard.digest,
              'source_fingerprint': session['source_fingerprint'], 'contract_sha256': fingerprint(contract),
              'baseline_record_hashes': {iid: file_hash(path) for iid, path in pending_certificates.items()}}
    if not commit_path.exists():
        dump(commit_path, commit)
    elif read(commit_path) != commit:
        raise ValueError('Immutable completed baseline run changed')
    for iid, path in pending_certificates.items():
        certificate = certificates / (fingerprint(iid)[:24] + '.json')
        if not certificate.exists():
            dump(certificate, {'request_id': iid, 'contract_sha256': fingerprint(contract),
                'record': {'path': str(path.relative_to(folder)), 'sha256': file_hash(path)},
                'completion': {'path': str(commit_path.relative_to(folder)), 'sha256': file_hash(commit_path)}})
    final = report(policy, outcomes, storage, qualified_shared, qualification)
    final.update(source_unchanged=True, engine_unchanged=True,
                 baseline_reference_instances=len(reference_uses),
                 original_request_scratch_growth=deployment.get('original_request_scratch_growth'))
    dump(folder / 'report.json', final)
    dump(folder / 'measurements.json', outcomes)
    dump(folder / 'run-completed.json', {'policy_sha256': fingerprint(policy), 'session_sha256': fingerprint(session),
        'complete_workload': final['status'] == 'complete', 'source_unchanged': True, 'engine_unchanged': True,
        'report_sha256': file_hash(folder / 'report.json'), 'measurements_sha256': file_hash(folder / 'measurements.json')})
    print(json.dumps(final), flush=True)
    return 0 if not final['unknown_instances'] else 2


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--policy', required=True)
    parser.add_argument('--database', required=True)
    parser.add_argument('--output', required=True)
    parser.add_argument('--runner', default='build/examples/cpp/benchmark_index_queries')
    parser.add_argument('--build-only', action='store_true')
    parser.add_argument('--deployment-reference', help='Completed exact build directory; validated and adopted without rebuilding')
    parser.add_argument('--baseline-reference', help='Immutable per-request baseline certificates from an earlier frozen policy run')
    parser.add_argument('--weight-qualification-report', '--weight-qualification',
                        help='Verified complete weight/presence-domain audit; required before admitting eliminated-producer pipeline benefit')
    parser.add_argument('--request-id', action='append', default=[], help='Pilot only these IDs; --resume later collects remaining requests without repeating finished attempts')
    parser.add_argument('--limit-requests', type=int, help='Pilot first N requests; scheduling only, --resume without limit appends remaining attempts')
    parser.add_argument('--resume', action='store_true')
    parser.add_argument('--query-batch-size', type=int, default=8)
    parser.add_argument('--timeout-seconds', type=int, default=300)
    parser.add_argument('--build-timeout-seconds', type=int, default=300)
    parser.add_argument('--max-rows', type=int, default=100000)
    args = parser.parse_args(argv)
    if min(args.query_batch_size, args.timeout_seconds, args.build_timeout_seconds, args.max_rows) <= 0:
        parser.error('Limits must be positive')
    if args.limit_requests is not None and args.limit_requests <= 0:
        parser.error('--limit-requests must be positive')
    source, folder, runner = Path(args.database).resolve(), Path(args.output).resolve(), Path(args.runner).resolve()
    if folder == source or source in folder.parents or folder in source.parents:
        parser.error('Output and original database paths must be disjoint')
    policy = validate_policy(read(args.policy))
    if not set(args.request_id) <= {r['id'] for r in policy['requests']}:
        parser.error('Unknown pilot request ID')
    folder.mkdir(parents=True, exist_ok=True)
    guard, source_before = runtime.EngineGuard(runner), runtime.snapshot(source)
    source_hash = fingerprint(source_before)
    for key, actual in (('source_dataset_fingerprint', source_hash), ('engine_fingerprint', guard.digest)):
        if key in policy['metadata'] and policy['metadata'][key] != actual:
            parser.error('Frozen ' + key + ' does not match current resources')
    session = {'format': 'frozen_index_policy_session_v1', 'policy_sha256': fingerprint(policy),
        'source': str(source), 'source_fingerprint': source_hash, 'engine': guard.digest,
        'runs': 1, 'warmup': 0, 'retry_attempts': 0, 'query_batch_size': args.query_batch_size,
        'timeout_seconds': args.timeout_seconds, 'build_timeout_seconds': args.build_timeout_seconds,
        'max_rows': args.max_rows, 'index_rewrite_policy': INDEX_REWRITE_POLICY}
    session_path = folder / 'session.json'
    if session_path.exists():
        if not args.resume or read(session_path) != session:
            parser.error('Existing frozen session differs or requires --resume')
    else:
        dump(session_path, session)
        dump(folder / 'frozen-policy.json', policy)
        dump(folder / 'source-snapshot-before.json', source_before)
    adoption = folder / 'deployment-adoption.json'
    state_path = folder / 'measurement-state.json'
    if args.resume and adoption.exists() and state_path.exists():
        deployed = read(adoption)
        sandbox, deployment = Path(deployed['sandbox']), deployed['deployment']
        state = read(state_path)
        if (deployment['build_contract'] != build_contract(policy) or deployment['engine'] != guard.digest
                or deployment['source_fingerprint'] != source_hash or read_snapshot(sandbox) != state['sandbox_snapshot']):
            parser.error('Resumed exact deployment state changed')
        verify_owned(sandbox, source)
        identity = deployed.get('reference')
        if identity:
            if args.deployment_reference and Path(args.deployment_reference).resolve() != Path(identity['directory']).resolve():
                parser.error('Resumed deployment reference identity changed')
            for name, expected in identity['files'].items():
                if Path(name).is_absolute() or '..' in Path(name).parts or file_hash(Path(identity['directory']) / name) != expected:
                    parser.error('Resumed immutable build proof changed')
    elif args.deployment_reference or (args.resume and (folder / 'deployment.json').exists()):
        ref = Path(args.deployment_reference).resolve() if args.deployment_reference else folder
        sandbox, deployment, identity = verify_deployment_reference(ref, policy, source, guard.digest, source_hash)
        dump(folder / 'deployment-reference.json', identity)
        dump(adoption, {'sandbox': str(sandbox), 'deployment': deployment, 'reference': identity})
    else:
        if (folder / 'sandbox-db').exists():
            parser.error('An incomplete existing clone cannot be rebuilt or adopted implicitly')
        sandbox, deployment = create_deployment(policy, source, folder, runner, guard, args.build_timeout_seconds, source_hash)
        dump(adoption, {'sandbox': str(sandbox), 'deployment': deployment})
    if args.build_only:
        guard.verify(full=True)
        if runtime.snapshot(source) != source_before:
            raise RuntimeError('Original source changed during exact deployment build')
        result = {'status': 'built_not_semantically_qualified', 'selected': policy['selected'],
                  'sandbox': str(sandbox), 'source_unchanged': True,
                  'storage': deployment['allocation_growth'], 'policy_sha256': fingerprint(policy)}
        dump(folder / 'build-completed.json', result)
        print(json.dumps(result), flush=True)
        return 0
    return measure_requests(policy, session, source, source_before, sandbox, deployment,
                            folder, runner, guard, args)


if __name__ == '__main__':
    sys.exit(main())
