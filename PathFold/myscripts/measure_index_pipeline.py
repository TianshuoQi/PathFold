#!/usr/bin/env python3
"""Qualify and measure BI15/19/20 pipelines in separate owned database copies.

Examples (this executes builds/queries only in newly created clones)::

    python myscripts/measure_index_pipeline.py --database /data/bi_sf1 \
        --requests history-train.jsonl --requests parameters-holdout.jsonl \
        --output logs/pipeline-run --templates bi15a bi19a bi20

Every original MATCH/SET producer and consumer is one sequential timed sample
under full_request. consumer_only has a different, verified preexisting-weight
baseline. Offline construction and maintenance are outside both objectives.
All complete weights and requested typed consumer results must pass before a
manual replacement becomes eligible. Failed/empty/truncated evidence is never
converted to zero cost or admitted as equivalence.
"""
from __future__ import annotations

import argparse
import copy
from fractions import Fraction
import hashlib
import json
import os
from pathlib import Path
import platform

if __package__:
    from . import measure_index_runtime as runtime
    from .index_pipeline_catalog import (CONTRACTS, PIPELINES, compare_weight_rows,
        instantiate_pipeline, make_pipeline_catalog, pipeline_request_job)
    from .index_runtime_batches import INDEX_REWRITE_POLICY
    from .index_runtime_costs import query_sha256, summarize_samples
    from .rewrite_index_query import decode, ident, tokens
else:
    import measure_index_runtime as runtime
    from index_pipeline_catalog import (CONTRACTS, PIPELINES, compare_weight_rows,
        instantiate_pipeline, make_pipeline_catalog, pipeline_request_job)
    from index_runtime_batches import INDEX_REWRITE_POLICY
    from index_runtime_costs import query_sha256, summarize_samples
    from rewrite_index_query import decode, ident, tokens


BACKEND = 'explicit_pipeline_weight_properties_v1'


class Unqualified(RuntimeError):
    """An incomplete or inequivalent stage, with preserved raw evidence."""

    def __init__(self, reason, *, status='unknown'):
        super().__init__(reason)
        self.status = status


def load_requests(paths, templates=PIPELINES, max_parameters_per_template=None, *, default_split='unspecified'):
    """Group arrivals without specializing any candidate or producer definition.

    An explicit parameter split is part of identity. A deterministic cap is a
    pilot, not permission to extrapolate its benefit to unscheduled arrivals.
    """
    if max_parameters_per_template is not None and max_parameters_per_template < 1:
        raise ValueError('Parameter cap must be positive')
    selected_templates = set(templates)
    groups, provenance = {}, []
    for path in map(Path, paths):
        digest = hashlib.sha256()
        with path.open('rb') as stream:
            for number, line in enumerate(stream, 1):
                digest.update(line)
                if not line.strip():
                    continue
                record = json.loads(line)
                template = record.get('template_id', record.get('template'))
                if template not in selected_templates:
                    continue
                count, parameters = record.get('count', 1), record.get('parameters')
                if isinstance(count, bool) or not isinstance(count, int) or count <= 0:
                    raise ValueError('Arrival counts must be positive integers')
                if not isinstance(parameters, dict):
                    raise ValueError('Explicit request parameters required at ' + str(path) + ':' + str(number))
                split = record.get('parameter_split', default_split)
                if not isinstance(split, str) or not split:
                    raise ValueError('Parameter split must be a nonempty string')
                key = runtime.fingerprint([template, split, parameters])
                row = groups.setdefault(key, {'id': template + '-params-' + key[:20],
                    'template_id': template, 'parameter_split': split,
                    'parameters': parameters, 'parameter_sha256': runtime.fingerprint(parameters),
                    'count': 0, 'records': 0})
                row['count'] += count
                row['records'] += 1
        provenance.append({'path': str(path.resolve()), 'sha256': digest.hexdigest()})
    rows, coverage = [], {}
    for template in sorted(selected_templates):
        candidates = sorted((row for row in groups.values() if row['template_id'] == template),
                            key=lambda row: (row['parameter_sha256'], row['id']))
        chosen = candidates[:max_parameters_per_template]
        rows.extend(chosen)
        coverage[template] = {'instances': len(candidates), 'arrivals': sum(r['count'] for r in candidates),
            'scheduled_instances': len(chosen), 'scheduled_arrivals': sum(r['count'] for r in chosen)}
        coverage[template]['unscheduled_arrivals'] = coverage[template]['arrivals'] - coverage[template]['scheduled_arrivals']
    return rows, {'inputs': provenance, 'templates': coverage,
        'cap_policy': 'Deterministic parameter hash; no extrapolation beyond scheduled instances',
        'source_distribution': 'Counts from supplied files; parameter pools with count=1 are not production arrival logs'}


def successful_rows(result, expected_ids):
    """Reject partial batches, duplicate IDs and every failed query/sample."""
    if not result.get('complete') or result.get('process_status') != 0:
        raise Unqualified('Incomplete batch or process failure: ' + str(result.get('process_status')))
    rows = result.get('queries', [])
    by_id = {row['id']: row for row in rows}
    if len(rows) != len(by_id) or set(by_id) != set(expected_ids):
        raise Unqualified('Runner did not return exactly the scheduled query IDs')
    for row in rows:
        if row.get('ok') is not True:
            raise Unqualified('Query failed: ' + row['id'] + ': ' + str(row.get('error')))
        try:
            signature = runtime.stable_signature(row)
        except ValueError as error:
            raise Unqualified(str(error)) from error
        if (not isinstance(signature[0], int) or isinstance(signature[0], bool) or signature[0] < 0
                or any(not isinstance(value, str) or len(value) != 64 for value in signature[1:])):
            raise Unqualified('Missing typed result signature')
    return by_id


def complete_export(row, arity):
    rows = row.get('rows')
    signature = runtime.stable_signature(row)
    if (not isinstance(rows, list) or len(rows) != signature[0]
            or any(not isinstance(values, list) or len(values) != arity for values in rows)):
        raise Unqualified('Missing, truncated or malformed complete export')
    return rows


def online_commands_sha256(commands):
    """Match RapidJSON's compact UTF-8 array representation in the runner."""
    return hashlib.sha256(json.dumps(commands, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()


def compare_consumers(reference, alternative, requests):
    """Full weight equality is separately required; empty consumers cannot admit."""
    failures, unknown, nonempty, disconnected = [], [], 0, 0
    for request in requests:
        qid = request['id']
        if qid not in reference or qid not in alternative:
            unknown.append(qid)
            continue
        if reference[qid].get('ok') is not True or alternative[qid].get('ok') is not True:
            unknown.append(qid)
            continue
        try:
            left, right = runtime.stable_signature(reference[qid]), runtime.stable_signature(alternative[qid])
        except ValueError:
            unknown.append(qid)
            continue
        if left != right:
            failures.append(qid)
        else:
            nonempty += left[0] > 0
            if request['template_id'] == 'bi15a':
                disconnected += reference[qid].get('rows') == [[-1.0]]
    status = 'failed' if failures else 'unknown' if unknown or not requests or not nonempty else 'passed'
    return {'status': status, 'compared_instances': len(requests) - len(unknown),
        'nonempty_instances': nonempty, 'mismatched_ids': failures, 'unknown_ids': unknown,
        'existing_disconnected_bi15_instances': disconnected,
        'scope': 'All scheduled parameter instances, exact ordered typed signatures; no extrapolation to unobserved parameters',
        'reason': 'At least one nonempty result required' if not nonempty else None}


def weighted_summary(measurements, requests, *, contract_id):
    """Do not mix contracts, omit failures, or extrapolate missing arrivals."""
    missing, baseline, manual, arrivals = [], Fraction(0), Fraction(0), 0
    for request in requests:
        row = measurements.get(request['id'])
        if not row or row.get('status') != 'passed':
            missing.append(request['id'])
            continue
        if row.get('contract_id') != contract_id:
            raise ValueError('Cannot mix pipeline contracts')
        count = request['count']
        baseline += Fraction(row['baseline']['seconds']) * count
        manual += Fraction(row['manual']['seconds']) * count
        arrivals += count
    return {'status': 'unknown' if missing or not arrivals else 'passed',
        'scheduled_instances': len(requests), 'measured_instances': len(requests) - len(missing),
        'scheduled_arrivals': sum(r['count'] for r in requests), 'measured_arrivals': arrivals,
        'unknown_ids': missing, 'observed_weighted_baseline_seconds': str(baseline) if arrivals else None,
        'observed_weighted_manual_seconds': str(manual) if arrivals else None,
        'speedup': str(baseline / manual) if not missing and manual > 0 else None,
        'weighted_saved_seconds': str(baseline - manual) if not missing and arrivals else None,
        'interpretation': 'Weighted isolated service-time medians on scheduled requests; not concurrent throughput, not a sum of stage medians'}


def storage_estimate(pipeline, contract_id, edge_count, growth):
    """Charge persistent scalar fields even when input already carries them.

    Allocated-file growth alone measures increments, not the complete selected
    object footprint. The cardinality estimate makes this distinction explicit;
    no BI19/20 weight field is silently free in the full-request contract.
    """
    fields = {}
    for command in pipeline['manual_materialization']['commands']:
        if command.lstrip().upper().startswith('FILL '):
            continue
        ts = [decode(t['text']) for t in tokens(command)]
        prefix = ['ALTER', 'TABLE', 'KNOWS', 'ADD', 'IF', 'NOT', 'EXISTS']
        if [t.upper() for t in ts[:7]] != prefix or len(ts) < 9 or ts[8].upper() not in ('INT64', 'DOUBLE'):
            raise Unqualified('Storage estimator requires declared KNOWS INT64/DOUBLE fields')
        fields[ts[7]] = {'property': ts[7], 'type': ts[8].upper(), 'bytes_per_edge': 8}
    shared = pipeline['producer']['original_property'] if contract_id == 'consumer_only' else None
    charged = [row for name, row in sorted(fields.items()) if name != shared]
    # A full scalar and null bitmap for every edge is a transparent estimate,
    # not a claim about the engine's compression/alignment implementation.
    payload = sum(edge_count * row['bytes_per_edge'] + (edge_count + 7) // 8 for row in charged)
    allowance = 4096 * len(charged)
    return {**growth, 'metadata_allowance_bytes': allowance,
        'cardinality_payload_estimate_bytes': payload,
        'conservative_budget_bytes': max(growth['allocated_file_growth_bytes'], payload) + allowance,
        'unit': 'bytes', 'evidence': 'mixed_measured_allocation_and_estimated_payload', 'charged_fields': charged,
        'budget_policy': 'Explicit conservative budget estimate; cannot be mixed unlabelled with normalized allocated-growth-only budget curves',
        'shared_original_field': shared,
        'reference': ('normalized input clone; all selected persistent fields are charged' if contract_id == 'full_request'
                      else 'normalized clone with verified original producer weights already present'),
        'bundle': pipeline['manual_materialization']['build_order'],
        'shared_objects_policy': 'Bundle only; count identical charged fields once in a selected union and retest that union',
        'provenance': 'Maximum of positive per-file allocated block increments and full-domain scalar-plus-null-bitmap estimate, plus explicit 4 KiB per charged field; not exact compressed storage'}


class PipelineCollector:
    def __init__(self, runner, database, output, *, runs=3, warmup=1, timeout=300,
                 max_weight_rows=10000000, max_result_rows=1000000, resources=None):
        self.runner, self.database, self.output = map(lambda p: Path(p).resolve(), (runner, database, output))
        if not self.database.is_dir():
            raise ValueError('Source database must already exist')
        if self.output.exists() or self.output == self.database or self.database in self.output.parents:
            raise ValueError('Output must be a new directory outside the original database')
        if runs < 1 or warmup < 0 or timeout <= 0 or min(max_weight_rows, max_result_rows) < 1:
            raise ValueError('Invalid repetitions, timeout or row caps')
        self.runs, self.warmup, self.timeout = runs, warmup, timeout
        self.max_weight_rows, self.max_result_rows = max_weight_rows, max_result_rows
        self.resources = resources or {'host': platform.node(), 'cpu_affinity': sorted(os.sched_getaffinity(0)),
            'runner_threads': 1, 'mode': 'serial isolated requests; no concurrent load generator'}
        self.output.mkdir(parents=True)
        self.before = runtime.snapshot(self.database)
        self.guard = runtime.EngineGuard(self.runner)
        self.report = {'format': 'index_pipeline_measurement_v1', 'status': 'running',
            'source_database': str(self.database), 'source_snapshot_sha256': runtime.fingerprint(self.before),
            'engine_fingerprint': self.guard.digest, 'index_rewrite_policy': INDEX_REWRITE_POLICY,
            'resources': self.resources, 'contracts': copy.deepcopy(CONTRACTS), 'pipelines': {},
            'raw_runs': [], 'clones': [], 'costs_exclude': ['schema setup', 'offline index construction', 'maintenance'],
            'timing_boundary': 'Runner clock surrounds sequential online producer Query calls and consumer Query; database opening, checkpoint on close, row export and result hashing are outside that clock',
            'storage_warning': 'Per-pipeline bundle increments are not additive across pipelines sharing physical fields; a selected union requires one clean-clone build'}
        self.save()

    def save(self):
        runtime.dump(self.output / 'report.json', self.report)

    def run(self, database, folder, stem, queries=(), *, commands=(), timed=False, row_cap=None):
        folder.mkdir(parents=True, exist_ok=True)
        evidence = {'folder': str(folder), 'stem': stem, 'database': str(database),
                    'input': str(folder / (stem + '-input.json')),
                    'output': str(folder / (stem + '-output.json')),
                    'log': str(folder / (stem + '.log')), 'status': 'running'}
        self.report['raw_runs'].append(evidence)
        self.save()
        result = runtime.run_batch(self.runner, database, list(queries), folder, stem,
            commands=commands, runs=self.runs if timed else 1, warmup=self.warmup if timed else 0,
            max_rows=row_cap or self.max_result_rows, timeout=self.timeout, guard=self.guard,
            resume=False)
        evidence.update(complete=result.get('complete', False), process_status=result.get('process_status'),
                        status='returned')
        try:
            rows = successful_rows(result, [q['id'] for q in queries])
        except Unqualified as error:
            evidence.update(status=error.status, reason=str(error))
            self.save()
            raise
        evidence['status'] = 'passed'
        self.save()
        return rows

    def clone(self, folder, name, context):
        database = folder / name
        self.guard.verify()
        runtime.clone_owned_database(self.database, database, context)
        raw = folder / (name + '-raw')
        raw.mkdir()
        normalization = runtime.normalize_owned_clone(self.runner, database, raw, guard=self.guard, timeout=self.timeout)
        self.report['clones'].append({'database': str(database), 'context': context,
            'raw_folder': str(raw), 'normalization': normalization,
            'is_audit': name == 'audit', 'source_database': str(self.database)})
        self.save()
        return database, raw

    def weight_export(self, database, folder, stem, property_name):
        cypher = ('MATCH(a:PERSON)-[k:KNOWS]->(b:PERSON) RETURN a.id AS sourceId,'
                  'b.id AS targetId,k.' + ident(property_name) + ' AS weight ORDER BY sourceId,targetId')
        raw = self.run(database, folder, stem, [{'id': stem, 'cypher': cypher,
            'ordered': True, 'export_rows': True}], row_cap=self.max_weight_rows)
        return complete_export(raw[stem], 3)

    def consumers(self, pipeline, requests, database, folder, stem, arm):
        jobs = [{'id': row['id'], 'cypher': instantiate_pipeline(pipeline, row['parameters'])['consumers'][arm],
                 'ordered': True, 'export_rows': True} for row in requests]
        return self.run(database, folder, stem, jobs)

    @staticmethod
    def require(record, reason):
        if record['status'] != 'passed':
            raise Unqualified(reason, status=record['status'])

    def qualify(self, pipeline, requests, folder, record):
        baseline_db, baseline_raw = self.clone(folder, 'baseline', pipeline['template_id'] + '/baseline')
        probes = pipeline['validation']['probes']
        topology = self.run(baseline_db, baseline_raw, 'topology', [
            {'id': name, 'cypher': probes[name], 'ordered': True, 'export_rows': True}
            for name in ('edge_count', 'unique_knows_endpoint_violations')], row_cap=self.max_weight_rows)
        counts = complete_export(topology['edge_count'], 1)
        if len(counts) != 1 or isinstance(counts[0][0], bool) or not isinstance(counts[0][0], int):
            raise Unqualified('Independent KNOWS edge count is missing')
        count = counts[0][0]
        record['knows_edge_count'] = count
        if complete_export(topology['unique_knows_endpoint_violations'], 3):
            raise Unqualified('Duplicate KNOWS endpoint pairs violate weight key precondition', status='failed')
        if count <= 0:
            raise Unqualified('Empty KNOWS domain cannot qualify this pipeline')
        if count > self.max_weight_rows:
            raise Unqualified('Complete weight domain exceeds the configured explicit export cap')
        producer = pipeline['producer']
        original_before = runtime.allocation_snapshot(baseline_db)
        self.run(baseline_db, baseline_raw, 'original-producer-setup', commands=[
            producer['baseline_build']['ddl'], producer['original_update_query']])
        record['baseline_original_state'] = {
            'allocation_growth': runtime.allocation_growth(original_before, runtime.allocation_snapshot(baseline_db)),
            'property': producer['original_property'],
            'scope': 'Transient online-output state in full_request; shared persistent prerequisite in consumer_only; never deducted from full_request selected storage'}
        original_rows = self.weight_export(baseline_db, baseline_raw, 'actual-set-weights', producer['original_property'])

        audit_db, audit_raw = self.clone(folder, 'audit', pipeline['template_id'] + '/audit-only')
        self.run(audit_db, audit_raw, 'audit-build', commands=(pipeline['validation']['reference_commands']
                 + pipeline['manual_materialization']['commands']))
        audited = self.run(audit_db, audit_raw, 'audit-complete-weights', [
            {'id': 'weights', 'cypher': probes['complete_weight_rows'], 'ordered': True, 'export_rows': True}],
            row_cap=self.max_weight_rows)
        combined = complete_export(audited['weights'], 4)
        reference_rows = [[row[0], row[1], row[2]] for row in combined]
        manual_rows = [[row[0], row[1], row[3]] for row in combined]
        record['original_set_vs_reference'] = compare_weight_rows(reference_rows, original_rows,
            complete=True, expected_edge_count=count)
        record['manual_vs_reference'] = compare_weight_rows(reference_rows, manual_rows,
            complete=True, expected_edge_count=count)
        self.save()
        self.require(record['original_set_vs_reference'], 'Actual original SET weights differ from the audit computation')
        self.require(record['manual_vs_reference'], 'Complete manual weights are not qualified against the original computation')
        reference = self.consumers(pipeline, requests, audit_db, audit_raw, 'reference-consumers', 'validation_reference')
        manual = self.consumers(pipeline, requests, audit_db, audit_raw, 'manual-consumers', 'manual')
        baseline = self.consumers(pipeline, requests, baseline_db, baseline_raw, 'baseline-consumers', 'baseline')
        record['audit_consumers'] = compare_consumers(reference, manual, requests)
        record['original_set_consumers'] = compare_consumers(reference, baseline, requests)
        self.save()
        self.require(record['audit_consumers'], 'Audit consumer result equivalence is unproved')
        self.require(record['original_set_consumers'], 'Actual original SET consumers do not match the audit reference')
        record['status'] = 'passed'
        self.save()
        return baseline_db, baseline_raw, baseline, reference_rows, count

    def measure_contract(self, contract_id, pipeline, requests, folder, qualified, record):
        baseline_db, baseline_raw, baseline_results, reference_rows, edge_count = qualified
        manual_db, manual_raw = self.clone(folder, contract_id + '-manual', pipeline['template_id'] + '/' + contract_id)
        if contract_id == 'consumer_only':
            self.run(manual_db, manual_raw, 'shared-original-prerequisite', commands=[
                pipeline['producer']['baseline_build']['ddl'], pipeline['producer']['original_update_query']])
            original_rows = self.weight_export(manual_db, manual_raw, 'shared-original-weights', pipeline['producer']['original_property'])
            prerequisite = compare_weight_rows(reference_rows, original_rows, complete=True, expected_edge_count=edge_count)
            record['shared_original_prerequisite'] = prerequisite
            self.require(prerequisite, 'Consumer-only shared original weights are not verified')
        before = runtime.allocation_snapshot(manual_db)
        commands = pipeline['manual_materialization']['commands']
        self.run(manual_db, manual_raw, 'manual-build', commands=commands)
        growth = runtime.allocation_growth(before, runtime.allocation_snapshot(manual_db))
        record['storage'] = storage_estimate(pipeline, contract_id, edge_count, growth)
        manual_rows = self.weight_export(manual_db, manual_raw, 'materialized-weights', pipeline['manual_materialization']['output_property'])
        record['materialized_weight_check'] = compare_weight_rows(reference_rows, manual_rows,
            complete=True, expected_edge_count=edge_count)
        self.require(record['materialized_weight_check'], 'Performance clone weights do not match the validated audit')
        manual_results = self.consumers(pipeline, requests, manual_db, manual_raw, 'preflight-consumers', 'manual')
        record['consumer_preflight'] = compare_consumers(baseline_results, manual_results, requests)
        self.require(record['consumer_preflight'], 'Performance clone consumer results are unproved')
        record['measurements'] = {}
        context = {'id': runtime.fingerprint([self.guard.digest, self.report['source_snapshot_sha256'],
            contract_id, pipeline['template_id'], requests, self.resources]),
            'fingerprints': {'engine': self.guard.digest}, 'physical_access_context': BACKEND}
        record['context'] = context
        for position, request in enumerate(requests):
            item = {'status': 'running', 'contract_id': contract_id, 'parameters': request['parameters'],
                    'count': request['count'], 'parameter_split': request.get('parameter_split', 'unspecified')}
            record['measurements'][request['id']] = item
            self.save()
            try:
                # Alternate paired order without cherry-picking parameters or
                # discarding slower/failed trials. Each call has its own warmup.
                for arm in (('baseline', 'manual') if position % 2 == 0 else ('manual', 'baseline')):
                    database, raw_folder = (baseline_db, baseline_raw) if arm == 'baseline' else (manual_db, manual_raw)
                    job = pipeline_request_job(pipeline, request['parameters'], contract_id=contract_id,
                                               arm=arm, query_id=request['id'])
                    job['prerequisites_verified'] = True
                    raw = self.run(database, raw_folder, contract_id + '-' + request['id'], [job], timed=True)[request['id']]
                    if runtime.stable_signature(raw) != runtime.stable_signature(baseline_results[request['id']]):
                        raise Unqualified('Timed results differ from the qualified authoritative result', status='failed')
                    if job['online_commands']:
                        if raw.get('cost_scope') != 'sequential_complete_request' or raw.get('online_commands_sha256') != online_commands_sha256(job['online_commands']):
                            raise Unqualified('Missing exact complete-request timing evidence')
                    summary_input = {**raw, 'context_id': context['id'], 'engine_fingerprint': self.guard.digest,
                        'physical_access_context': BACKEND, 'query_sha256': query_sha256(job['cypher'])}
                    item[arm] = summarize_samples(summary_input, context, min_samples=self.runs, min_warmup=self.warmup)
                    item[arm]['timed_stages'] = job['timed_stages']
                    item[arm]['raw_output'] = str(raw_folder / (contract_id + '-' + request['id'] + '-output.json'))
                item['status'] = 'passed'
            except (Unqualified, ValueError) as error:
                item.update(status=getattr(error, 'status', 'unknown'), reason=str(error))
            self.save()
        # The online baseline may mutate only its own original output. Verify
        # the full domain again after the requests; consumer signatures alone
        # cannot prove that it did not corrupt unvisited KNOWS weights.
        post_rows = self.weight_export(baseline_db, baseline_raw, contract_id + '-post-weights', pipeline['producer']['original_property'])
        record['baseline_post_weight_check'] = compare_weight_rows(reference_rows, post_rows,
            complete=True, expected_edge_count=edge_count)
        self.require(record['baseline_post_weight_check'], 'Baseline weights changed outside the validated producer semantics')
        record['summary'] = weighted_summary(record['measurements'], requests, contract_id=contract_id)
        record['summaries_by_parameter_split'] = {split: weighted_summary(record['measurements'],
            [r for r in requests if r.get('parameter_split', 'unspecified') == split], contract_id=contract_id)
            for split in sorted({r.get('parameter_split', 'unspecified') for r in requests})}
        if len(record['summaries_by_parameter_split']) > 1:
            record['summary']['split_warning'] = 'Combined supplied counts only; use separate split summaries for training and held-out evaluation, never select using held-out costs'
        record['status'] = record['summary']['status']
        self.save()

    def collect(self, catalog, requests, *, contracts=CONTRACTS, qualification_only=False, request_provenance=None):
        if not contracts or set(contracts) - set(CONTRACTS):
            raise ValueError('Unknown pipeline contract')
        if len({r['id'] for r in requests}) != len(requests):
            raise ValueError('Duplicate request identities')
        for request in requests:
            if (not isinstance(request['id'], str) or not request['id']
                    or any(c not in 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_' for c in request['id'])):
                raise ValueError('Request ID must contain only letters, numbers, hyphens and underscores')
            if request['template_id'] not in catalog['pipelines']:
                raise ValueError('Request refers to an undeclared pipeline')
            if isinstance(request['count'], bool) or not isinstance(request['count'], int) or request['count'] <= 0:
                raise ValueError('Request counts must be positive integers')
        self.report['request_provenance'] = request_provenance
        self.report['catalog_sha256'] = runtime.fingerprint(catalog)
        self.report['qualification_only'] = qualification_only
        runtime.dump(self.output / 'catalog.json', catalog)
        runtime.dump(self.output / 'requests.json', requests)
        try:
            for template, pipeline in catalog['pipelines'].items():
                scheduled = [r for r in requests if r['template_id'] == template]
                record = {'status': 'running', 'qualification': {'status': 'running'}, 'contracts': {},
                          'scheduled_instances': len(scheduled), 'scheduled_arrivals': sum(r['count'] for r in scheduled),
                          'semantic_risk': pipeline['manual_materialization']['semantic_risk']}
                self.report['pipelines'][template] = record
                folder = self.output / template
                folder.mkdir()
                if not scheduled:
                    record.update(status='unknown', reason='No scheduled parameter instances')
                    continue
                try:
                    qualified = self.qualify(pipeline, scheduled, folder, record['qualification'])
                    if qualification_only:
                        record['status'] = 'qualified_unmeasured'
                        continue
                    for contract_id in contracts:
                        contract_record = {'status': 'running', 'contract_id': contract_id}
                        record['contracts'][contract_id] = contract_record
                        try:
                            self.measure_contract(contract_id, pipeline, scheduled, folder, qualified, contract_record)
                        except Unqualified as error:
                            contract_record.update(status=error.status, reason=str(error))
                    record['status'] = ('passed' if all(r['status'] == 'passed' for r in record['contracts'].values()) else 'unknown')
                except Unqualified as error:
                    record['qualification'].update(status=error.status, reason=str(error))
                    record.update(status=error.status, reason=str(error))
                self.save()
            self.report['status'] = 'finished'
        except BaseException as error:
            self.report.update(status='interrupted', error=str(error))
            raise
        finally:
            self.report['source_unchanged'] = runtime.snapshot(self.database) == self.before
            try:
                self.guard.verify(full=True)
                self.report['engine_unchanged'] = True
            except RuntimeError as error:
                self.report.update(engine_unchanged=False, engine_error=str(error))
            if not self.report['source_unchanged'] or not self.report['engine_unchanged']:
                self.report.update(status='invalidated', admission_status='invalidated',
                    invalidation_reason='Source or engine changed; no collected cost is eligible')
                for pipeline in self.report['pipelines'].values():
                    pipeline.update(prior_status=pipeline['status'], status='invalidated')
                    for contract in pipeline['contracts'].values():
                        contract.update(prior_status=contract['status'], status='invalidated')
                        if 'summary' in contract:
                            contract['summary'].update(status='invalidated', speedup=None, weighted_saved_seconds=None)
                        for summary in contract.get('summaries_by_parameter_split', {}).values():
                            summary.update(status='invalidated', speedup=None, weighted_saved_seconds=None)
                        for measurement in contract.get('measurements', {}).values():
                            measurement.update(prior_status=measurement['status'], status='invalidated')
            else:
                self.report['admission_status'] = 'per_pipeline_and_contract_status_only'
            self.save()
        return self.report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--database', required=True, type=Path)
    parser.add_argument('--runner', type=Path, default=Path(__file__).resolve().parents[1] / 'build/examples/cpp/benchmark_index_queries')
    parser.add_argument('--requests', required=True, action='append', type=Path, help='JSONL history or parameter pool; may be repeated')
    parser.add_argument('--default-parameter-split', default='unspecified', help='Label records lacking parameter_split; explicit record labels are preserved')
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--templates', nargs='+', choices=sorted(PIPELINES), default=sorted(PIPELINES))
    parser.add_argument('--contracts', nargs='+', choices=sorted(CONTRACTS), default=list(CONTRACTS))
    parser.add_argument('--max-parameters-per-template', type=int)
    parser.add_argument('--qualification-only', action='store_true')
    parser.add_argument('--runs', type=int, default=3)
    parser.add_argument('--warmup', type=int, default=1)
    parser.add_argument('--timeout', type=float, default=300)
    parser.add_argument('--max-weight-rows', type=int, default=10000000)
    parser.add_argument('--max-result-rows', type=int, default=1000000)
    args = parser.parse_args(argv)
    requests, provenance = load_requests(args.requests, args.templates, args.max_parameters_per_template,
                                        default_split=args.default_parameter_split)
    catalog = make_pipeline_catalog()
    catalog['pipelines'] = {k: v for k, v in catalog['pipelines'].items() if k in args.templates}
    collector = PipelineCollector(args.runner, args.database, args.output, runs=args.runs,
        warmup=args.warmup, timeout=args.timeout, max_weight_rows=args.max_weight_rows,
        max_result_rows=args.max_result_rows)
    report = collector.collect(catalog, requests, contracts=args.contracts,
        qualification_only=args.qualification_only, request_provenance=provenance)
    print(json.dumps({'report': str(args.output / 'report.json'), 'status': report['status'],
        'pipelines': {k: v['status'] for k, v in report['pipelines'].items()}}, indent=2))
    return 0 if report['status'] == 'finished' and all(
        row['status'] in ('passed', 'qualified_unmeasured') for row in report['pipelines'].values()) else 2


if __name__ == '__main__':
    raise SystemExit(main())
