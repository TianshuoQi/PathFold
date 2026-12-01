#!/usr/bin/env python3
"""Read-only full-domain qualification of frozen automatic producer outputs.

Reference values come only from completed original SET exports, never manual
index values. Selected deployments are not modified. Every selected native
weight/presence field is exported once; this audit does not measure speed.
"""
import argparse
from decimal import Decimal
import hashlib
import json
from pathlib import Path

import yaml

if __package__:
    from . import measure_index_runtime as runtime
    from .measure_frozen_index_policy import validate_policy, verify_deployment_reference, build_contract, read_snapshot
    from .rewrite_index_query import Unsupported, ident
else:
    import measure_index_runtime as runtime
    from measure_frozen_index_policy import validate_policy, verify_deployment_reference, build_contract, read_snapshot
    from rewrite_index_query import Unsupported, ident


def read(path):
    return json.loads(Path(path).read_text())


def file_hash(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def required_substitutions(policy):
    """Deduplicate fields across all parameter instances, retaining proof IDs."""
    found = {}
    for request in policy['requests']:
        baseline, selected = request['baseline'], request['selected']
        if not baseline.get('online_commands') or selected.get('online_commands'):
            continue
        proof = selected.get('evidence', {}).get('static_proof', {})
        substitutions = proof.get('producer_substitutions')
        if not substitutions:
            raise Unsupported('A producer-free selected request lacks its automatic full-materialization proof')
        original_hashes = baseline.get('evidence', {}).get('original_sha256', {})
        for substitution in substitutions:
            row = dict(substitution)
            domain = row.get('domain', {})
            if (row.get('producer_execution') != 'eliminated_by_complete_materialization'
                    or domain.get('total_carrier_domain') is not True or domain.get('unique_endpoints') is not True
                    or len(domain.get('typed_endpoint_pairs', [])) != 1
                    or row.get('candidate_id') not in selected['requires']
                    or row.get('candidate_id') not in policy['selected']
                    or not row.get('presence_property') or not row.get('replacement_property')
                    or row.get('source_id') not in original_hashes):
                raise Unsupported('Incomplete automatic producer field/domain proof')
            row['original_update_sha256'] = original_hashes[row['source_id']]
            if row['original_update_sha256'] not in {
                    hashlib.sha256(command.encode()).hexdigest() for command in baseline['online_commands']}:
                raise Unsupported('Original producer hash does not identify an actual baseline update')
            key = row['source_id'], row['candidate_id'], row['replacement_property'], row['presence_property']
            if key in found and found[key] != row:
                raise Unsupported('Repeated parameter requests disagree about their producer proof')
            found[key] = row
    return [found[key] for key in sorted(found)]


def export_query(substitution, schema):
    domain = substitution['domain']
    source, destination = domain['typed_endpoint_pairs'][0]
    relation = domain['relationship_type']
    vertices = {row['type_name']: row for row in schema['schema']['vertex_types']}
    primary = []
    for label in (source, destination):
        keys = vertices[label].get('primary_keys', [])
        if len(keys) != 1:
            raise Unsupported('A typed weight export needs one declared endpoint primary key')
        primary.append(keys[0])
    return ('MATCH(a:' + ident(source) + ')-[r:' + ident(relation) + ']->(b:' + ident(destination) + ') '
            'RETURN a.' + ident(primary[0]) + ' AS sourceId,b.' + ident(primary[1]) + ' AS targetId,'
            'r.' + ident(substitution['replacement_property']) + ' AS weight,'
            'r.' + ident(substitution['presence_property']) + ' AS present ORDER BY sourceId,targetId')


def complete_export(raw, *, expected_columns, expected_count):
    """Validate one full, typed, single-observation export before comparisons."""
    if type(expected_count) is not int or expected_count < 0:
        raise ValueError('An independent nonnegative integer carrier count is required')
    if raw.get('complete') is not True or raw.get('process_status', 0) != 0:
        raise ValueError('Weight export did not complete successfully')
    queries = raw.get('queries', [])
    if len(queries) != 1 or queries[0].get('ok') is not True:
        raise ValueError('Expected exactly one successful full-domain export')
    row = queries[0]
    samples = row.get('samples', [])
    if (row.get('columns') != expected_columns or len(samples) != 1 or samples[0].get('phase') != 'timed'
            or samples[0].get('ok') is not True or samples[0].get('row_count') != expected_count
            or len(row.get('rows', [])) != expected_count):
        raise ValueError('Weight export schema, single sample or complete carrier count differs')
    runtime.stable_signature(row)
    return row


def compare_native_rows(reference, selected, expected_count):
    """Exact typed-key/weight comparison; every native presence bit must be true."""
    left = complete_export(reference, expected_columns=['sourceId', 'targetId', 'weight'], expected_count=expected_count)
    right = complete_export(selected, expected_columns=['sourceId', 'targetId', 'weight', 'present'], expected_count=expected_count)
    if (left.get('types') != right.get('types', [])[:3] or len(right.get('types', [])) != 4
            or right['types'][3] != 8 or left['types'][2] != 6):
        raise ValueError('Native/reference endpoint or DOUBLE weight types differ, or presence is not BOOL')

    def mapping(rows, presence):
        values = {}
        for row in rows:
            if len(row) != (4 if presence else 3):
                raise ValueError('Malformed full-domain weight row')
            key = tuple(row[:2])
            if any(isinstance(v, bool) or not isinstance(v, (int, str)) for v in key) or key in values:
                raise ValueError('Invalid or duplicate typed carrier endpoint')
            if presence and row[3] is not True:
                raise ValueError('Native materialization is absent on at least one carrier')
            if isinstance(row[2], bool) or not isinstance(row[2], (int, float)):
                raise ValueError('A weighted path requires a finite numeric scalar')
            value = Decimal(str(row[2]))
            if not value.is_finite() or value < 0:
                raise ValueError('A weighted path requires a finite nonnegative weight')
            values[key] = value
        return values

    a, b = mapping(left['rows'], False), mapping(right['rows'], True)
    missing = sorted(set(a) - set(b))
    extra = sorted(set(b) - set(a))
    mismatch = sorted(key for key in set(a) & set(b) if a[key] != b[key])
    canonical = lambda data: runtime.fingerprint(sorted((s, t, str(v)) for (s, t), v in data.items()))
    return {'status': 'passed' if not (missing or extra or mismatch) else 'failed',
            'expected_edges': expected_count, 'reference_rows': len(a), 'selected_rows': len(b),
            'all_presence_true': True, 'missing_endpoints': len(missing), 'extra_endpoints': len(extra),
            'mismatched_values': len(mismatch), 'mismatch_examples': [
                {'sourceId': s, 'targetId': t, 'reference': str(a[s, t]), 'selected': str(b[s, t])}
                for s, t in mismatch[:20]], 'reference_weights_sha256': canonical(a),
            'selected_weights_sha256': canonical(b), 'types': left['types']}


def load_original_reference(directory, report, substitution):
    """Resolve a reference by source hashes, not benchmark or manual index ID."""
    matches = [(name, record) for name, record in report['pipelines'].items()
               if record.get('normalized_source_sha256') == substitution['source_sha256']
               and record.get('original_update_sha256') == substitution['original_update_sha256']]
    if len(matches) != 1:
        raise ValueError('No unique completed original SET reference matches the automatic source')
    name, record = matches[0]
    if Path(name).name != name or record.get('status') != 'passed':
        raise ValueError('Original SET reference name/status is invalid')
    files = {key: Path(directory) / (name + suffix) for key, suffix in {
        'set_input': '-actual-original-SET-input.json', 'set_output': '-actual-original-SET-output.json',
        'export_input': '-actual-original-export-input.json', 'export_output': '-actual-original-export-output.json'}.items()}
    job, completed, export_job, raw = [read(files[key]) for key in ('set_input', 'set_output', 'export_input', 'export_output')]
    if (completed.get('complete') is not True or job.get('queries') != [] or export_job.get('commands') != []
            or Path(job['database']).resolve() != Path(report['original_set_database']).resolve()
            or export_job.get('database') != job.get('database')
            or sum(hashlib.sha256(command.encode()).hexdigest() == substitution['original_update_sha256']
                   for command in job['commands']) != 1):
        raise ValueError('Reference is not the recorded original online SET followed by a read-only export')
    row = complete_export(raw, expected_columns=['sourceId', 'targetId', 'weight'], expected_count=report['expected_edges'])
    expected = record['comparisons']['original_set_vs_normalized_source']
    digest = runtime.fingerprint(sorted((s, t, str(Decimal(str(value)))) for s, t, value in row['rows']))
    if expected.get('status') != 'passed' or digest != expected['original_sha256']:
        raise ValueError('Original SET export values differ from the completed reference audit')
    return raw, {'reference_name': name, 'files': {str(path.resolve()): file_hash(path) for path in files.values()},
                 'original_update_sha256': substitution['original_update_sha256'], 'weight_rows_sha256': digest}


def validate_frozen_weight_qualification(path, policy, deployment, engine, source_fingerprint):
    """Verify an immutable audit and return qualified shared consumer IDs.

    Bind to the deployment's initial built snapshot; the measurement controller
    separately validates its current/resumed mutable state. Query-result
    equivalence still has to pass for every parameter request. Import this
    helper lazily from the runner to avoid its CLI helper import cycle.
    """
    path = Path(path).resolve()
    if path.is_dir():
        path = path / 'report.json'
    report = read(path)
    if report.get('status') != 'passed' or report.get('source_unchanged') is not True or report.get('engine_unchanged') is not True:
        raise ValueError('Weight qualification is incomplete or did not preserve its source/engine')
    needs = [request for request in policy['requests']
             if request['baseline'].get('online_commands', []) != request['selected'].get('online_commands', [])]
    if report.get('format') == 'frozen_automatic_weight_audit_v1':
        expected = required_substitutions(policy)
        if (report.get('policy_sha256') != runtime.fingerprint(policy)
                or report.get('source_fingerprint') != source_fingerprint or report.get('engine') != engine
                or report.get('build_contract_sha256') != runtime.fingerprint(build_contract(policy))
                or report.get('selected_snapshot_sha256') != runtime.fingerprint(deployment['snapshot'])
                or Path(report['sandbox']).resolve() != Path(deployment['sandbox']).resolve()
                or report.get('selected_unchanged') is not True
                or report.get('full_domain_weight_and_presence_qualified') is not True
                or report.get('required_substitutions') != expected):
            raise ValueError('Automatic qualification does not match the frozen policy/deployment/resources')
        reference_path = Path(report['original_reference_report'])
        if file_hash(reference_path) != report['original_reference_report_sha256']:
            raise ValueError('Original SET reference report changed after qualification')
        audits = report.get('audits', [])
        if len(audits) != len(expected) or [row['substitution'] for row in audits] != expected:
            raise ValueError('Automatic qualification omits or duplicates a required native field')
        for item in audits:
            comparison = item['comparison']
            count = comparison.get('expected_edges')
            if (comparison.get('status') != 'passed' or type(count) is not int or count < 0
                    or comparison.get('reference_rows') != count or comparison.get('selected_rows') != count
                    or comparison.get('all_presence_true') is not True
                    or any(comparison.get(key) != 0 for key in ('missing_endpoints', 'extra_endpoints', 'mismatched_values'))
                    or not comparison.get('reference_weights_sha256')
                    or comparison.get('reference_weights_sha256') != comparison.get('selected_weights_sha256')):
                raise ValueError('Native weight/presence comparison is incomplete or mismatched')
            for file, digest in item['reference']['files'].items():
                if file_hash(file) != digest:
                    raise ValueError('Original SET reference artifact changed after qualification')
            for field in ('selected_export_input', 'selected_export_output'):
                if file_hash(item[field]) != item[field + '_sha256']:
                    raise ValueError('Selected full-domain export artifact changed after qualification')
        if any(request['selected'].get('online_commands') for request in needs):
            raise Unsupported('Changed partial producer execution is not qualified by a materialized-field audit')
        return {request['shared_query_id'] for request in needs}
    if report.get('format') != 'frozen_original_manual_weight_audit_v1':
        raise ValueError('Unknown frozen weight qualification format')
    # This branch only validates the fixed comparison policy's existing audit;
    # its values and choices never participate in automatic optimization.
    metadata = policy.get('metadata', {})
    frozen = metadata.get('weight_qualification', {})
    if (metadata.get('pool') != 'manual' or Path(frozen.get('report_path', '')).resolve() != path
            or frozen.get('report_sha256') != file_hash(path)
            or report.get('engine_digest') != engine or report.get('source_snapshot_sha256') != source_fingerprint
            or report.get('manual_snapshot_sha256') != runtime.fingerprint(deployment['snapshot'])
            or Path(report['manual_performance_database']).resolve() != Path(deployment['sandbox']).resolve()
            or report.get('manual_performance_database_unchanged') is not True
            or report.get('topology_qualified') is not True):
        raise ValueError('Fixed manual weight qualification does not match its adopted deployment/resources')
    original_policy_path = Path(metadata['policy_source'])
    if file_hash(original_policy_path) != metadata['policy_source_sha256']:
        raise ValueError('Original fixed manual policy artifact changed')
    original_policy = read(original_policy_path)
    if original_policy.get('catalog_sha256') != report.get('catalog_sha256') or set(original_policy['selected']) != set(policy['selected']):
        raise ValueError('Manual field qualification belongs to another fixed catalog or selected set')
    originals = {request['id']: request for request in original_policy['requests']}
    qualified = set()
    for request in needs:
        if request['selected'].get('online_commands'):
            raise Unsupported('Manual qualification does not cover changed online producer computations')
        original = originals[request['id']]
        for field in ('cypher', 'online_commands', 'requires'):
            fallback = [] if field != 'cypher' else None
            if request['selected'].get(field, fallback) != original['selected'].get(field, fallback):
                raise ValueError('Measured selected request differs from the qualified fixed manual policy')
        template = request['template_id']
        record = report['pipelines'][template]
        if record.get('status') != 'passed' or record['comparisons']['manual_vs_actual_original_set'].get('status') != 'passed':
            raise ValueError('Manual weights have not passed against the actual original update')
        actual_hashes = [hashlib.sha256(command.encode()).hexdigest() for command in request['baseline']['online_commands']]
        evidence = request['baseline'].get('evidence', {})
        if (actual_hashes != [record['original_update_sha256']]
                or set(evidence.get('normalized_source_sha256', {}).values()) != {record['normalized_source_sha256']}):
            raise ValueError('Manual audit reference is not this frozen original full request')
        qualified.add(request['shared_query_id'])
    return qualified


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('policy', 'deployment-reference', 'original-weight-audit', 'output'):
        parser.add_argument('--' + name, required=True)
    parser.add_argument('--runner', default='build/examples/cpp/benchmark_index_queries')
    parser.add_argument('--timeout-seconds', type=int, default=300)
    args = parser.parse_args(argv)
    if args.timeout_seconds <= 0:
        parser.error('Timeout must be positive')
    folder = Path(args.output).resolve()
    if folder.exists():
        parser.error('Use a fresh audit output directory; existing single-attempt evidence is never overwritten')
    policy = validate_policy(read(args.policy))
    substitutions = required_substitutions(policy)
    reference_dir = Path(args.original_weight_audit).resolve()
    reference = read(reference_dir / 'report.json')
    guard = runtime.EngineGuard(Path(args.runner).resolve())
    source = Path(reference['source']).resolve()
    source_snapshot = runtime.snapshot(source)
    source_hash = runtime.fingerprint(source_snapshot)
    if (reference.get('status') != 'passed' or reference.get('source_unchanged') is not True
            or reference.get('engine_unchanged') is not True or reference.get('topology_qualified') is not True
            or reference.get('engine_digest') != guard.digest or reference.get('source_snapshot_sha256') != source_hash):
        raise ValueError('Original SET reference belongs to an unverified or different graph/engine')
    sandbox, deployment, deployment_proof = verify_deployment_reference(args.deployment_reference, policy, source,
                                                                       guard.digest, source_hash)
    if folder == sandbox or sandbox in folder.parents or folder == source or source in folder.parents:
        raise ValueError('Audit evidence must be outside the source and selected databases')
    before = read_snapshot(sandbox)
    schema = yaml.safe_load((sandbox / 'graph.yaml').read_text())
    folder.mkdir(parents=True)
    identity = {'format': 'frozen_automatic_weight_audit_v1', 'policy_sha256': runtime.fingerprint(policy),
        'policy_file_sha256': file_hash(args.policy), 'source': str(source), 'source_fingerprint': source_hash,
        'engine': guard.digest, 'sandbox': str(sandbox.resolve()), 'selected_snapshot_sha256': runtime.fingerprint(before),
        'build_contract_sha256': runtime.fingerprint(build_contract(policy)), 'deployment_proof': deployment_proof,
        'original_reference_report': str((reference_dir / 'report.json').resolve()),
        'original_reference_report_sha256': file_hash(reference_dir / 'report.json'),
        'required_substitutions': substitutions, 'runs': 1, 'warmup': 0,
        'reference_source': 'Completed original SET exports only; no manual index values are used',
        'consumer_results_qualified': False, 'actual_speedup_measured': False}
    runtime.dump(folder / 'status.json', {**identity, 'status': 'running'})
    audits = []
    for index, substitution in enumerate(substitutions):
        stem = 'native-weight-' + runtime.fingerprint(substitution)[:20]
        try:
            original, provenance = load_original_reference(reference_dir, reference, substitution)
            query = {'id': stem, 'cypher': export_query(substitution, schema), 'ordered': True, 'export_rows': True}
            runtime.dump(folder / (stem + '-attempt.json'), {'query': query, 'policy': 'one read-only attempt; no retry'})
            raw = runtime.run_batch(Path(args.runner).resolve(), sandbox, [query], folder, stem,
                commands=[], runs=1, warmup=0, max_rows=reference['expected_edges'] + 1,
                timeout=args.timeout_seconds, guard=guard)
            comparison = compare_native_rows(original, raw, reference['expected_edges'])
            audit = {'substitution': substitution, 'comparison': comparison, 'reference': provenance,
                     'selected_export_input_sha256': file_hash(folder / (stem + '-input.json')),
                     'selected_export_output_sha256': file_hash(folder / (stem + '-output.json')),
                     'selected_export_input': str((folder / (stem + '-input.json')).resolve()),
                     'selected_export_output': str((folder / (stem + '-output.json')).resolve())}
        except (ValueError, KeyError, TypeError, OSError) as error:
            audit = {'substitution': substitution, 'comparison': {'status': 'unknown', 'reason': str(error)}}
        audits.append(audit)
        runtime.dump(folder / 'progress.json', {'completed': index + 1, 'required': len(substitutions), 'audits': audits})
    guard.verify(full=True)
    if runtime.snapshot(source) != source_snapshot or read_snapshot(sandbox) != before:
        raise RuntimeError('Original or selected database changed during the read-only weight audit')
    report = {**identity, 'status': 'passed' if all(row['comparison']['status'] == 'passed' for row in audits) else 'failed_or_unknown',
              'audits': audits, 'source_unchanged': True, 'selected_unchanged': True, 'engine_unchanged': True,
              'full_domain_weight_and_presence_qualified': all(row['comparison']['status'] == 'passed' for row in audits)}
    runtime.dump(folder / 'report.json', report)
    runtime.dump(folder / 'status.json', {'status': report['status'], 'audit_count': len(audits),
                                        'report_sha256': file_hash(folder / 'report.json')})
    print(json.dumps({'status': report['status'], 'audit_count': len(audits), 'report': str(folder / 'report.json')}))
    return 0 if report['status'] == 'passed' else 2


if __name__ == '__main__':
    raise SystemExit(main())
