"""Sample complete source groups by a uniformly sampled, single-label key.

The sampling unit is a graph key, never an input row of an aggregate. Failed or
zero-hit samples retain the planner prior. No latency enters the output model.
"""
import argparse
import hashlib
import math
from pathlib import Path
import random
import re
import struct
import queue
import threading
from concurrent.futures import ThreadPoolExecutor

from .history import read, save
from myscripts import measure_index_runtime as runtime
from myscripts.rewrite_index_query import query_stages


def source_key(source):
    return hashlib.sha256(source.strip().encode()).hexdigest()


def prepare(source, domains, populations, keys, sample_size=512):
    stage = query_stages(source)[-1]
    if stage['keyword'] != 'RETURN' or source[stage['tail']:].strip(' ;\n\t'):
        raise ValueError('Source needs a final RETURN without a row-removing tail')
    choices = [(populations[d[0]], i, d[0]) for i, d in enumerate(domains) if len(d) == 1]
    if not choices:
        raise ValueError('No single-label grouping key; retain prior')
    population, index, label = max(choices)
    expression = stage['items'][index]['expression'].replace('`', '').strip()
    match = re.fullmatch(r'([A-Za-z_][A-Za-z_0-9]*)(\.id)?', expression)
    if not match:
        raise ValueError('Sampling requires a direct graph key or its declared INT64 id')
    binding = match[1]
    # Labels are fixed by the original bound key domain. No DISTINCT or
    # aggregate keys are added or removed by this transformation.
    ids = keys(label, min(sample_size, population))
    if len(set(ids)) != len(ids):
        raise ValueError('Sampled primary keys are not unique')
    projection = ', '.join(item['expression'] + ' AS __sample_' + str(i)
                           for i, item in enumerate(stage['items']))
    result_key = '__sample_' + str(index) + ('' if match[2] else '.id')
    query = (source[:stage['projection']] + '\nWITH * WHERE `' + binding + '`.id IN ['
             + ','.join(map(str, ids)) + ']\nWITH ' + ('DISTINCT ' if stage['distinct'] else '')
             + projection + '\nRETURN ' + result_key + ' AS sampled_id, count(*) AS source_rows')
    return {'query': query, 'population': population, 'sample_size': len(ids),
            'sample_ids': ids, 'label': label, 'key_index': index}


def summarize(job, rows):
    values = {key: 0 for key in job['sample_ids']}
    for key, count in rows:
        if key not in values or type(count) is not int or count < 0:
            raise ValueError('Invalid sampled source result')
        values[key] += count
    n, population = len(values), job['population']
    total = sum(values.values())
    if not total and n < population:
        raise ValueError('Zero sample hits do not establish an empty source; retain prior')
    mean = total / n if n else 0
    variance = sum((v - mean) ** 2 for v in values.values()) / (n - 1) if n > 1 else 0
    error = population * math.sqrt(max(0, 1 - n / population) * variance / n) if n else 0
    estimate = population * mean
    return {'estimated_rows': math.ceil(estimate), 'standard_error_rows': error,
            'normal_95_interval': [max(0, estimate - 1.96 * error), estimate + 1.96 * error],
            'interval_is_guarantee': False, 'sample_size': n, 'population': population,
            'observed_source_rows': total, 'sample_key_label': job['label'],
            'method': 'uniform_key_cluster_horvitz_thompson', 'latency_used': False}


def collect(base, previous, enumeration, manual_storage, output, sample_size=512, resume=False):
    output = Path(output).resolve()
    output.mkdir(exist_ok=resume, parents=True)
    stats = read(base)
    populations = {v['type_name']: v['count'] for v in stats['vertex_type_statistics']}
    previous = Path(previous)
    source = Path(read(previous / 'session.json')['database'])
    baseline_snapshot = runtime.snapshot(source)
    runner = Path('build/examples/cpp/benchmark_index_queries').resolve()
    guard = runtime.EngineGuard(runner)
    manual_result = next(r for r in read(previous / 'results.json')['rows']
                         if r['pool'] == 'manual' and r['budget_bytes'] == 315432984)
    manual_source = Path(read(previous / 'measurements' / manual_result['policy_id'] / 'deployment-adoption.json')['sandbox'])
    # Only dependency values are read from this clone; no result/latency or
    # measured footprint is used to estimate any candidate.
    contract = {'source_snapshot': runtime.fingerprint(baseline_snapshot), 'engine_digest': guard.digest,
                'base_sha256': source_key(Path(base).read_text()), 'enumeration_sha256': source_key(Path(enumeration).read_text()),
                'manual_sha256': source_key(Path(manual_storage).read_text()), 'sample_size': sample_size}
    contract_path = output / 'contract.json'
    if contract_path.exists() and read(contract_path) != contract:
        raise ValueError('Statistics resumption inputs changed')
    save(contract_path, contract)
    databases = {}
    for pool, origin in [('automatic', source), ('manual', manual_source)]:
        for slot in range(4):
            path = output / (pool + '-db' + ('' if slot == 0 else '-' + str(slot)))
            if not path.exists():
                runtime.clone_owned_database(origin, path, 'read-only source key sample')
            elif not resume or not (path / '.index-runtime-sandbox').exists():
                raise ValueError('Cannot adopt unowned statistics database')
            databases[pool, slot] = path
    def keys(label, n):
        positions = random.Random('view-selection-key-sample-v1:' + label).sample(range(populations[label]), n)
        path = source / 'checkpoint' / ('indexer_vertex_map_' + label + '.keys')
        with path.open('rb') as file:
            values = []
            for position in positions:
                file.seek(position * 8)
                values.append(struct.unpack('<q', file.read(8))[0])
        return sorted(values)
    jobs = []
    for candidate in read(enumeration)['candidates']:
        labels = {node['binding']: node['labels'] for node in candidate['nodes']}
        jobs.append(('automatic', candidate['id'], candidate['source_query'], [labels[k] for k in candidate['keys']]))
    for identifier, spec in read(manual_storage)['specifications'].items():
        jobs.append(('manual', identifier, spec['source_query'], spec['key_domains']))
    evidence, observations = {}, {}
    slots = queue.SimpleQueue()
    for slot in range(4): slots.put(slot)
    local = threading.local()
    def run_job(item):
        if not hasattr(local, 'slot'): local.slot = slots.get()
        pool, identifier, source_query, domains = item
        digest = source_key(source_query)
        try:
            job = prepare(source_query, domains, populations, keys, sample_size)
            query = {'id': identifier, 'cypher': job['query'], 'export_rows': True, 'ordered': False}
            old_input, old_output = output / (identifier + '-input.json'), output / (identifier + '-output.json')
            raw = None
            if resume and old_input.exists() and old_output.exists():
                prior, result = read(old_input), read(old_output)
                if prior['queries'] == [query] and not prior['commands'] and result.get('complete'):
                    raw = dict(result, process_status=0, completed_statistics_reused=True)
            save(output / (identifier + '-sample.json'), job)
            if raw is None:
                raw = runtime.run_batch(runner, databases[pool, local.slot], [query], output, identifier, runs=1, warmup=0,
                    max_rows=sample_size + 1, timeout=90, guard=guard)
            if not raw.get('complete') or raw.get('process_status') != 0 or len(raw.get('queries', [])) != 1 or not raw['queries'][0].get('ok'):
                raise ValueError('Sample query failed or timed out; retain planner prior')
            record = summarize(job, raw['queries'][0]['rows'])
            return identifier, {'status': 'estimated', 'source_sha256': digest, **record}
        except (ValueError, KeyError, IndexError) as error:
            return identifier, {'status': 'prior_fallback', 'reason': str(error), 'source_sha256': digest}
    # These are independent, read-only statistics queries, not timed benchmark
    # trials. The actual performance campaign remains strictly serial.
    with ThreadPoolExecutor(max_workers=4) as executor:
        for number, (identifier, record) in enumerate(executor.map(run_job, jobs)):
            evidence[identifier] = record
            if record['status'] == 'estimated':
                observations[record['source_sha256']] = {k: v for k, v in record.items() if k not in ('status', 'source_sha256')}
            save(output / 'progress.json', evidence)
            print(number + 1, len(jobs), identifier, record['status'], flush=True)
    guard.verify(full=True)
    if runtime.snapshot(source) != baseline_snapshot:
        raise ValueError('Source database changed')
    stats['selection_statistics']['source_cardinalities'] = observations
    stats['selection_statistics']['source_cardinality_rule'] = 'Uniform key cluster sample; point estimate, normal interval recorded; failed/zero samples retain prior.'
    save(output / 'statistics.json', stats)
    save(output / 'completed.json', {'status': 'completed', 'jobs': len(jobs), 'estimated': len(observations),
        'engine_digest': guard.digest, 'source_unchanged': True, 'latency_used': False})


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    for name in ('base', 'previous', 'enumeration', 'manual-storage', 'output'):
        p.add_argument('--' + name, type=Path, required=True)
    p.add_argument('--sample-size', type=int, default=512)
    p.add_argument('--resume', action='store_true')
    collect(**vars(p.parse_args()))
