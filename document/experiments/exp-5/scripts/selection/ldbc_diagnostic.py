"""BI17 suffix-coverage control on the same unlimited automatic deployment."""
import argparse
import copy
from fractions import Fraction as F
from pathlib import Path

from .history import read, save, sha
from myscripts.measure_frozen_index_policy import validate_policy, main as measure
from myscripts.measure_frozen_index_policy import read_snapshot
from myscripts import measure_index_runtime as runtime


def rewrite_bi17_suffix(text):
    old = 'MATCH (message1)-[:REPLYOF*0..4294967295]->(post1:POST)<-[:CONTAINEROF]-(forum1)'
    lines = [line for line in text.splitlines() if 'IVF_' in line and
             '`forum2`' in line and '`message2`' in line]
    if len(lines) != 1 or text.count(old) != 1 or text.count('post1') != 1:
        raise ValueError('Expected one existing root lookup and one unused-post suffix lookup')
    replacement = (lines[0].replace('`forum2`', '`forum1`').replace('`message2`', '`message1`')
                   .replace('`__iv_read_0_0`', '`__iv_read_suffix_0`'))
    return text.replace(old, replacement), {'original': old, 'replacement': replacement,
        'existing_mapping': lines[0], 'removed_post_variable_unused': True,
        'scope': 'Reuse the identical materialized FORUM-to-message mapping for the second root lookup; current bound request must independently match the baseline'}


def prepare(output):
    output = Path(output).resolve()
    item, = [p for p in read(output / 'unique-policies.json') if p['pool'] == 'automatic' and p['selected_count']]
    original = validate_policy(read(item['policy']))
    policy = copy.deepcopy(original)
    request, = [r for r in policy['requests'] if r['template_id'] == 'bi17']
    request['selected']['cypher'], proof = rewrite_bi17_suffix(request['selected']['cypher'])
    request['selected']['suffix_diagnostic'] = proof
    request['selected_plan_id'] = 'diagnostic-bi17-two-root-lookups'
    policy['metadata'].update(diagnostic_plan_chosen_after_measurement=True,
        model_optimality_applies_to_diagnostic=False, frozen_index_set_unchanged=True)
    policy = validate_policy(policy)
    folder = output / 'bi17-suffix-diagnostic'
    save(folder / 'policy.json', policy)
    save(folder / 'provenance.json', {'source_policy': item['policy'], 'source_policy_sha256': sha(item['policy']),
        'source_measurement': str(output / 'measurements' / item['id']), 'request_id': request['id'],
        'same_index_set': True, 'new_index_builds': False, 'rewrite': proof,
        'hypothesis': 'The automatic pool materializes a root mapping, but its generated BI17 plans do not rewrite the post-WITH suffix'})
    return folder


def collect(output):
    output = Path(output).resolve()
    folder = output / 'bi17-suffix-diagnostic'
    provenance = read(folder / 'provenance.json')
    source = read(output / 'session.json')['database']
    baseline, = [p for p in read(output / 'unique-policies.json') if not p['selected_count']]
    return measure(['--policy', str(folder / 'policy.json'), '--database', source,
        '--output', str(folder / 'timing'), '--deployment-reference', provenance['source_measurement'],
        '--baseline-reference', str(output / 'measurements' / baseline['id']),
        '--request-id', provenance['request_id'], '--query-batch-size', '1',
        '--timeout-seconds', '600', '--build-timeout-seconds', '1800'])


def summarize(output):
    folder = Path(output).resolve() / 'bi17-suffix-diagnostic'
    provenance = read(folder / 'provenance.json')
    source = Path(provenance['source_measurement'])
    original = read(source / 'measurements.json')
    if not read(source / 'qualified-report.json')['qualified_complete_workload']:
        raise ValueError('Original complete automatic workload is not qualified')
    result = read(folder / 'timing/measurements.json')[provenance['request_id']]
    if result['status'] != 'measured':
        raise ValueError('Supplemental BI17 request did not match the baseline')
    requests = read(folder / 'policy.json')['requests']
    baseline = sum(F(r['weight']) * F(original[r['id']]['baseline_seconds']) for r in requests)
    observed = copy.deepcopy(original)
    observed[provenance['request_id']] = result
    selected = sum(F(r['weight']) * F(observed[r['id']]['selected_seconds']) for r in requests)
    weight = sum(F(r['weight']) for r in requests)
    save(folder / 'report.json', {'status': 'measured_same_deployment_composition',
        'baseline_seconds': result['baseline_seconds'], 'original_automatic_seconds': original[provenance['request_id']]['selected_seconds'],
        'supplemental_seconds': result['selected_seconds'], 'query_speedup': str(F(result['baseline_seconds']) / F(result['selected_seconds'])),
        'composed_workload_speedup': str(baseline / selected), 'composed_weighted_mean_seconds': str(selected / weight),
        'reused_unchanged_request_count': len(requests) - 1, 'newly_measured_request_count': 1,
        'same_selected_deployment': True, 'model_optimality_applies': False,
        'scope': '21 unchanged request observations from the same exact selected deployment plus one new BI17 rewrite observation; not an independent second full-workload pass',
        'original_measurements_sha256': sha(source / 'measurements.json'),
        'supplemental_measurements_sha256': sha(folder / 'timing/measurements.json')})


def check_root_domain(output):
    """Compare complete typed message/forum bags, beyond an empty BI17 result."""
    output = Path(output).resolve()
    folder = output / 'bi17-suffix-diagnostic/root-domain'
    folder.mkdir(parents=True, exist_ok=True)
    items = read(output / 'unique-policies.json')
    baseline, = [p for p in items if not p['selected_count']]
    automatic, = [p for p in items if p['pool'] == 'automatic' and p['selected_count']]
    manual, = [p for p in items if p['pool'] == 'manual' and p['selected_count']]
    runner = Path('build/examples/cpp/benchmark_index_queries').resolve()
    guard = runtime.EngineGuard(runner)
    if guard.digest != read(output / 'session.json')['engine_fingerprint']:
        raise ValueError('Engine changed before root-domain qualification')
    rows = {}
    projection = ' RETURN label(m) AS messageType,m.id AS messageId,f.id AS forumId'
    queries = {
        'original': 'MATCH (m:COMMENT:POST)-[:REPLYOF*0..]->(:POST)<-[:CONTAINEROF]-(f:FORUM)',
        'manual': 'MATCH (m:COMMENT:POST)-[:ROOT_FORUM]->(f:FORUM)',
        'automatic': 'MATCH (f:FORUM)-[:`IVF_8a5b707d58d6f78e-native_FORUM_COMMENT`|`IVF_8a5b707d58d6f78e-native_FORUM_POST`]->(m:COMMENT:POST)'}
    for label, item in [('original', baseline), ('manual', manual), ('automatic', automatic)]:
        measured = output / 'measurements' / item['id']
        database = Path(read(measured / 'deployment-adoption.json')['sandbox'])
        before = read_snapshot(database)
        if before != read(measured / 'measurement-state.json')['sandbox_snapshot']:
            raise ValueError('Completed deployment changed before domain check')
        result_path = folder / (label + '-result.json')
        if result_path.exists():
            raise ValueError('A domain attempt exists; inspect its result before any repetition')
        raw = runtime.run_batch(runner, database, [{'id': label, 'cypher': queries[label] + projection,
            'ordered': False, 'export_rows': False}], folder, label, runs=1, warmup=0,
            max_rows=4000000, timeout=600, guard=guard)
        save(result_path, raw)
        if raw.get('complete') is not True or raw.get('process_status') != 0:
            raise ValueError('Incomplete root-domain query: ' + label)
        q, = raw['queries'];sample, = q['samples']
        if q.get('ok') is not True or sample.get('ok') is not True or sample['phase'] != 'timed':
            raise ValueError('Invalid root-domain sample')
        if read_snapshot(database) != before:
            raise ValueError('Read-only domain query changed the deployment')
        rows[label] = {'rows': sample['row_count'], 'bag_sha256': sample['result_sha256'],
            'columns': q['columns'], 'types': q['types'], 'file': str(result_path), 'sha256': sha(result_path)}
    guard.verify(full=True)
    equal = all(all(rows[label][k] == rows['original'][k] for k in ('rows', 'bag_sha256', 'columns', 'types'))
                for label in ('manual', 'automatic'))
    save(folder / 'report.json', {'status': 'passed' if equal else 'failed', 'domains': rows,
        'comparison': 'Complete unordered typed message/forum bags against original recursive traversal; not sampled query outputs',
        'engine': guard.digest, 'databases_unchanged': True})


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stage', choices=['prepare', 'measure', 'report', 'domain'])
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args(argv)
    return {'prepare': prepare, 'measure': collect, 'report': summarize, 'domain': check_root_domain}[args.stage](args.output)


if __name__ == '__main__':
    main()
