"""Post-measurement full-domain weight qualification, without rerunning SETs.

Original reference fields were produced by the timed baseline requests. Audit
exports run only after performance collection; they cannot warm those queries.
"""
import argparse
import json
import re
from pathlib import Path

from .history import read, save, sha
from myscripts import measure_index_runtime as runtime
from myscripts.measure_frozen_index_policy import (validate_policy, read_snapshot,
    runner_job, sample, needs_weight_qualification, referenced_baseline, report)
from myscripts.audit_frozen_automatic_weights import (required_substitutions,
    complete_export, compare_native_rows)

IDENT = r'(?:`([^`]+)`|([A-Za-z_][A-Za-z_0-9]*))'


def path_weight(text):
    matches = re.findall(r'WSHORTEST\s*\(\s*' + IDENT + r'\s*\)', text, re.I)
    fields = {a or b for a, b in matches}
    if len(fields) != 1:
        raise ValueError('Expected one explicit weighted-path property')
    return fields.pop()


def assigned_field(commands):
    if len(commands) != 1:
        raise ValueError('This audit requires one parameter-independent SET producer')
    fields = re.findall(r'\bSET\s+(?:`[^`]+`|[A-Za-z_][A-Za-z_0-9]*)\s*\.\s*' + IDENT + r'\s*=', commands[0], re.I)
    if len(fields) != 1:
        raise ValueError('Expected one original producer assignment')
    return fields[0][0] or fields[0][1]


def export_text(field, presence=None):
    if '`' in field or (presence and '`' in presence):
        raise ValueError('Invalid field identifier')
    return ('MATCH(a:PERSON)-[r:KNOWS]->(b:PERSON) RETURN a.id AS sourceId,'
            'b.id AS targetId,r.`' + field + '` AS weight' +
            (',r.`' + presence + '` AS present' if presence else '') +
            ' ORDER BY sourceId,targetId')


def audit(output, runner, timeout=600):
    output = Path(output).resolve()
    session = read(output / 'session.json')
    policies = read(output / 'unique-policies.json')
    base_item, = [p for p in policies if p['selected_count'] == 0]
    base_dir = output / 'measurements' / base_item['id']
    base_policy = validate_policy(read(base_item['policy']))
    base_state = read(base_dir / 'measurement-state.json')
    reference_db = Path(base_state['baseline_database'])
    guard = runtime.EngineGuard(Path(runner).resolve())
    source = Path(session['database'])
    source_before = runtime.snapshot(source)
    if (guard.digest != session['engine_fingerprint'] or
            runtime.fingerprint(source_before) != session['source_dataset_fingerprint'] or
            read_snapshot(reference_db) != base_state['baseline_snapshot']):
        raise ValueError('Engine, source, or completed baseline state changed')
    folder = output / 'weight-audit'
    folder.mkdir(exist_ok=True)
    baseline_allocation = runtime.allocation_snapshot(reference_db)
    allocation_path = folder / 'completed-baseline-allocation.json'
    if allocation_path.exists() and read(allocation_path) != baseline_allocation:
        raise ValueError('Completed common baseline allocation changed')
    save(allocation_path, baseline_allocation)
    original = {}
    for request in base_policy['requests']:
        if not request['baseline']['online_commands']:
            continue
        sid = request['shared_query_id']
        field = assigned_field(request['baseline']['online_commands'])
        if field != path_weight(request['baseline']['cypher']):
            raise ValueError('Original SET target is not the consumer weight')
        raw, proof = referenced_baseline(base_dir, read(base_dir / 'baseline-contract.json'), request)
        sample(raw, request['id'], runner_job(request, 'baseline'))
        item = {'field': field, 'commands': request['baseline']['online_commands']}
        if sid in original and original[sid]['producer'] != item:
            raise ValueError('Producer is not constant across parameter instances')
        original.setdefault(sid, {'producer': item, 'receipts': []})['receipts'].append(proof)
    if len({r['producer']['field'] for r in original.values()}) != len(original):
        raise ValueError('Original requests overwrite one another’s reference fields')

    def export(database, stem, text, max_rows):
        result_path = folder / (stem + '-result.json')
        job = {'id': 'export', 'cypher': text, 'ordered': True, 'export_rows': True}
        if result_path.exists():
            saved = read(folder / (stem + '-input.json'))
            if saved['queries'] != [job] or Path(saved['database']) != database or saved['commands']:
                raise ValueError('Cached audit export contract changed')
            raw = json.loads(result_path.read_text())
        else:
            raw = runtime.run_batch(Path(runner).resolve(), database, [job], folder, stem,
                runs=1, warmup=0, max_rows=max_rows, timeout=timeout, guard=guard)
            save(result_path, raw)
        return raw, {str(p): sha(p) for p in (result_path, folder / (stem + '-input.json'),
                                            folder / (stem + '-output.json')) if p.exists()}

    count, count_files = export(reference_db, 'carrier-count',
        'MATCH(a:PERSON)-[r:KNOWS]->(b:PERSON) RETURN count(r) AS count ORDER BY count', 2)
    count_row = complete_export(count, expected_columns=['count'], expected_count=1)
    expected = count_row['rows'][0][0]
    if type(expected) is not int or expected <= 0:
        raise ValueError('Invalid independent KNOWS carrier count')
    references = {}
    for sid, value in original.items():
        raw, files = export(reference_db, 'original-' + sid, export_text(value['producer']['field']), expected + 1)
        complete_export(raw, expected_columns=['sourceId', 'targetId', 'weight'], expected_count=expected)
        references[sid] = raw
        value['export_files'] = files
    save(folder / 'original-reference.json', {'expected_edges': expected, 'count_files': count_files,
        'producer_requests': original, 'reference_state_sha256': runtime.fingerprint(base_state),
        'method': 'Read-only exports of original fields after their single timed SET; no producer rerun'})

    results = {}
    for item in policies:
        identifier = item['id']
        policy = validate_policy(read(item['policy']))
        measured = output / 'measurements' / identifier
        if not (measured / 'run-completed.json').exists():
            results[identifier] = {'status': 'measurement_not_completed'}
            continue
        state = read(measured / 'measurement-state.json')
        completion = read(measured / 'run-completed.json')
        if (state['policy_sha256'] != runtime.fingerprint(policy) or
                completion['policy_sha256'] != runtime.fingerprint(policy) or
                completion['measurements_sha256'] != sha(measured / 'measurements.json') or
                completion['source_unchanged'] is not True or completion['engine_unchanged'] is not True):
            raise ValueError('Completed measurement does not certify this frozen policy')
        database = Path(read(measured / 'deployment-adoption.json')['sandbox'])
        if read_snapshot(database) != state['sandbox_snapshot']:
            raise ValueError('Measured selected database changed: ' + identifier)
        cases, qualified = {}, set()
        required = [r for r in policy['requests'] if needs_weight_qualification(r)]
        substitutions = required_substitutions(policy) if item['pool'] == 'automatic' else []
        for request in required:
            sid = request['shared_query_id']
            if request['baseline']['online_commands'] != original[sid]['producer']['commands']:
                raise ValueError('Selected policy has a different original producer')
            field = path_weight(request['selected']['cypher'])
            if sid in cases:
                if (cases[sid]['selected_property'] != field or
                        cases[sid]['online_commands'] != request['selected']['online_commands']):
                    raise ValueError('Selected producer varies between parameter instances')
                continue
            presence = None
            if item['pool'] == 'automatic' and not request['selected']['online_commands']:
                sub, = [s for s in substitutions if s['replacement_property'] == field]
                if sub['property'] != original[sid]['producer']['field']:
                    raise ValueError('Native substitution changes the source weight field')
                presence = sub['presence_property']
            elif request['selected']['online_commands']:
                if assigned_field(request['selected']['online_commands']) != field:
                    raise ValueError('Selected partial producer does not write its consumer field')
            query = export_text(field, presence)
            if presence is None:
                query = query.replace(' AS weight ORDER', ' AS weight,true AS present ORDER')
            raw, files = export(database, identifier + '-' + sid, query, expected + 1)
            comparison = compare_native_rows(references[sid], raw, expected)
            cases[sid] = {'selected_property': field, 'presence_property': presence,
                'online_commands': request['selected']['online_commands'], 'comparison': comparison, 'files': files}
            if comparison['status'] == 'passed':
                qualified.add(sid)
        if read_snapshot(database) != state['sandbox_snapshot']:
            raise ValueError('Audit modified selected database')
        selected_allocation = runtime.allocation_snapshot(database)
        growth = runtime.allocation_growth(baseline_allocation, selected_allocation)
        # Both databases completed exactly the same parameter workload. The
        # first reopen expands original scratch columns even with zero indexes;
        # those measured common bytes must not be charged to the first index.
        storage_proof = {'method': 'Positive per-file allocation versus completed empty-index workload deployment',
            'baseline_allocation': str(allocation_path), 'baseline_allocation_sha256': sha(allocation_path),
            'selected_allocation': selected_allocation, 'allocation_growth': growth,
            'pre_measurement_raw_storage_bytes': read(measured / 'report.json')['storage_bytes'],
            'measurement_state_sha256': sha(measured / 'measurement-state.json')}
        save(measured / 'actual-storage.json', storage_proof)
        proof = {'format': 'post_measurement_original_SET_weight_audit_v1',
            'status': 'passed' if len(qualified) == len(cases) else 'failed',
            'required_shared_queries': sorted(cases), 'qualified_shared_queries': sorted(qualified),
            'policy_sha256': runtime.fingerprint(policy), 'engine': guard.digest,
            'source_fingerprint': session['source_dataset_fingerprint'],
            'measurement_state_sha256': sha(measured / 'measurement-state.json'),
            'measurement_sha256': sha(measured / 'measurements.json'),
            'completion_sha256': sha(measured / 'run-completed.json'),
            'original_reference': str(folder / 'original-reference.json'),
            'original_reference_sha256': sha(folder / 'original-reference.json'),
            'selected_database_unchanged': True, 'cases': cases}
        save(measured / 'post-measurement-weight-audit.json', proof)
        storage = growth['allocated_file_growth_bytes']
        result = report(policy, read(measured / 'measurements.json'), storage, qualified,
            {'status': proof['status'], 'path': str(measured / 'post-measurement-weight-audit.json'),
             'sha256': sha(measured / 'post-measurement-weight-audit.json')})
        result['storage_method'] = storage_proof['method']
        result['actual_storage_evidence'] = str(measured / 'actual-storage.json')
        save(measured / 'qualified-report.json', result)
        results[identifier] = {'status': proof['status'], 'qualified': sorted(qualified),
            'full_workload_speedup': result['full_workload_speedup'],
            'audit_sha256': sha(measured / 'post-measurement-weight-audit.json'),
            'storage_sha256': sha(measured / 'actual-storage.json')}
        print(identifier, results[identifier], flush=True)
    guard.verify(full=True)
    if runtime.snapshot(source) != source_before or read_snapshot(reference_db) != base_state['baseline_snapshot']:
        raise ValueError('Audit modified original source or baseline reference')
    save(folder / 'report.json', {'status': 'passed' if all(r['status'] == 'passed' for r in results.values()) else 'incomplete',
        'source_unchanged': True, 'engine_unchanged': True, 'baseline_unchanged': True, 'policies': results})


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--runner', type=Path, default=Path('build/examples/cpp/benchmark_index_queries'))
    parser.add_argument('--timeout', type=int, default=600)
    args = parser.parse_args(argv)
    audit(args.output, args.runner, args.timeout)


if __name__ == '__main__':
    main()
