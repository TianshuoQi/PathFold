"""Collect bounded typed statistics on an isolated clone, without latency feedback."""
import argparse
import json
import math
from pathlib import Path

import yaml

from .history import save, sha
from myscripts import measure_index_runtime as runtime
from myscripts.index_stage_statistics import fingerprint, parameter_fingerprint


def read(path):
    return json.loads(Path(path).read_text())


def quoted(name):
    return '`' + name.replace('`', '``') + '`'


def property_type(spec):
    if 'string' in spec: return 'STRING'
    if 'temporal' in spec: return 'DATE' if 'date' in spec['temporal'] else 'TIMESTAMP'
    return {'DT_SIGNED_INT32': 'INT32', 'DT_SIGNED_INT64': 'INT64',
            'DT_UNSIGNED_INT32': 'UINT32', 'DT_UNSIGNED_INT64': 'UINT64',
            'DT_FLOAT': 'FLOAT', 'DT_DOUBLE': 'DOUBLE', 'DT_BOOL': 'BOOL'}.get(spec.get('primitive_type'), 'UNKNOWN')


def count(value):
    if type(value) is not int or value < 0:
        raise ValueError('Expected a nonnegative integer count')
    return value


def collect(previous, output, *, max_queries=512, max_rows=100000, timeout_seconds=600):
    if max_queries <= 0 or max_rows <= 0 or timeout_seconds <= 0:
        raise ValueError('Statistics budgets must be positive')
    previous, output = Path(previous).resolve(), Path(output).resolve()
    if output.exists(): raise ValueError('Use a new statistics directory')
    output.mkdir(parents=True)
    session = read(previous / 'session.json')
    source = Path(session['database'])
    before = runtime.snapshot(source)
    schema = yaml.safe_load((source / 'graph.yaml').read_text())['schema']
    runner = Path('build/examples/cpp/benchmark_index_queries').resolve()
    guard = runtime.EngineGuard(runner)
    requests = read(previous / 'requests.json')
    parameters, parameter_types = {}, {}
    for request in requests:
        query_id = request['shared_query_id']
        values, types = request['parameters'], request.get('parameter_types', {})
        if query_id in parameters and parameter_fingerprint(parameters[query_id], parameter_types[query_id]) != parameter_fingerprint(values, types):
            raise ValueError('Multiple parameter instances require an explicit distribution: ' + query_id)
        parameters[query_id], parameter_types[query_id] = values, types
    model = {'version': 1, 'properties': {}, 'query_parameters': parameters,
             'query_parameter_types': parameter_types,
             'dataset_fingerprint': fingerprint(before), 'schema_fingerprint': sha(source / 'graph.yaml'),
             'parameter_scope': 'Same fixed representative instances as the frozen benchmark; no latency input.',
             'uses_measured_query_latencies': False,
             'range_prior': 'Uniform interior with finite-NDV endpoint mass; no joint histogram model.',
             'statistics_source': 'Typed graph and property counts from read-only scans in an isolated clone'}
    statistics = {'vertex_type_statistics': [], 'edge_type_statistics': []}
    jobs, queries, vertices, edges = {}, [], {}, {}

    def add(identifier, cypher, **job):
        if identifier in jobs: raise ValueError('Duplicate statistics job: ' + identifier)
        jobs[identifier] = job
        queries.append({'id': identifier, 'cypher': cypher, 'ordered': False, 'export_rows': True})

    for node in schema['vertex_types']:
        label = node['type_name']
        vertices[label] = {'type_name': label, 'type_id': node['type_id']}
        model['properties'][label] = {}
        add('vertex:' + label, f'MATCH (n:{quoted(label)}) RETURN count(*) AS total',
            kind='vertex', label=label)
        for prop in node.get('properties', []):
            name, typ = prop['property_name'], property_type(prop['property_type'])
            if name not in ('name', 'creationDate', 'birthday', 'gender', 'length'): continue
            small = typ == 'STRING'
            prefix = f'MATCH (n:{quoted(label)}) RETURN '
            value = 'n.' + quoted(name)
            sql = (prefix + f'{value} AS value, count(*) AS frequency' if small else
                   prefix + f'count(*) AS total, count({value}) AS present, count(DISTINCT {value}) AS ndv, '
                            f'min({value}) AS minimum, max({value}) AS maximum')
            add('property:' + label + '.' + name, sql, kind='property', label=label,
                property=name, values=small, type=typ)
    for edge in schema.get('edge_types', []):
        relation = edge['type_name']
        record = {'type_name': relation, 'type_id': edge['type_id'], 'vertex_type_pair_statistics': []}
        statistics['edge_type_statistics'].append(record)
        for pair in edge['vertex_type_pair_relations']:
            start, end = pair['source_vertex'], pair['destination_vertex']
            identifier = 'edge:' + json.dumps([relation, start, end], separators=(',', ':'))
            entry = {'source_vertex': start, 'destination_vertex': end}
            record['vertex_type_pair_statistics'].append(entry)
            edges[identifier] = entry
            add(identifier, f'MATCH (s:{quoted(start)})-[r:{quoted(relation)}]->(d:{quoted(end)}) RETURN count(*) AS total',
                kind='edge')
    if len(queries) > max_queries:
        raise ValueError(f'Statistics require {len(queries)} queries, exceeding max_queries={max_queries}')
    database = output / 'db'
    runtime.clone_owned_database(source, database, 'typed graph statistics; no performance observations used')
    provenance = {'source': str(source), 'engine_digest': guard.digest,
                  'requests_sha256': sha(previous / 'requests.json'), 'schema_sha256': sha(source / 'graph.yaml'),
                  'uses_measured_query_latencies': False, 'query_count': len(queries),
                  'max_queries': max_queries, 'max_rows': max_rows, 'timeout_seconds': timeout_seconds}
    try:
        raw = runtime.run_batch(runner, database, queries, output, 'properties', runs=1, warmup=0,
                                max_rows=max_rows, timeout=timeout_seconds, guard=guard)
        results = raw.get('queries', [])
        identifiers = [result.get('id') for result in results]
        if (not raw.get('complete') or raw.get('process_status') != 0 or len(identifiers) != len(set(identifiers))
                or set(identifiers) != set(jobs)):
            raise ValueError('Incomplete or mismatched statistics jobs')
        # Validate all domain counts before using them to check property totals.
        by_id = {result['id']: result for result in results}
        for identifier, job in jobs.items():
            result = by_id[identifier]
            if not result.get('ok'): raise ValueError('Statistics query failed: ' + identifier)
            if job['kind'] not in ('vertex', 'edge'): continue
            rows = result.get('rows', [])
            if len(rows) != 1 or len(rows[0]) != 1: raise ValueError('Invalid graph count: ' + identifier)
            target = vertices[job['label']] if job['kind'] == 'vertex' else edges[identifier]
            target['count'] = count(rows[0][0])
        for identifier, job in jobs.items():
            if job['kind'] != 'property': continue
            rows = by_id[identifier].get('rows', [])
            expected = vertices[job['label']]['count']
            if job['values']:
                values, nulls, total = {}, 0, 0
                for row in rows:
                    if len(row) != 2: raise ValueError('Invalid frequency row: ' + identifier)
                    value, frequency = row[0], count(row[1])
                    total += frequency
                    if value is None: nulls += frequency
                    elif not isinstance(value, str) or value in values:
                        raise ValueError('Invalid or duplicate typed string frequency: ' + identifier)
                    else: values[value] = frequency
                item = {'count': total, 'ndv': sum(n > 0 for n in values.values()), 'nulls': nulls, 'values': values}
            else:
                if len(rows) != 1 or len(rows[0]) != 5: raise ValueError('Invalid property projection: ' + identifier)
                total, present, ndv, minimum, maximum = rows[0]
                total, present, ndv = count(total), count(present), count(ndv)
                if not 0 <= ndv <= present <= total: raise ValueError('Inconsistent property counts: ' + identifier)
                if not present and (minimum is not None or maximum is not None or ndv):
                    raise ValueError('Inconsistent property extrema: ' + identifier)
                if present:
                    if not ndv or minimum is None or maximum is None:
                        raise ValueError('Missing non-NULL property domain: ' + identifier)
                    for value in (minimum, maximum):
                        if job['type'] in ('DATE', 'TIMESTAMP') or job['type'].startswith(('INT', 'UINT')):
                            if type(value) is not int: raise ValueError('Expected exact integer extrema: ' + identifier)
                        elif type(value) not in (int, float) or not math.isfinite(value):
                            raise ValueError('Expected finite numeric extrema: ' + identifier)
                    if minimum > maximum: raise ValueError('Reversed property extrema: ' + identifier)
                item = {'count': total, 'ndv': ndv, 'nulls': total - present, 'min': minimum, 'max': maximum}
                if job['type'] in ('DATE', 'TIMESTAMP'): item['time_unit'] = 'epoch_milliseconds'
            if item['count'] != expected: raise ValueError('Property and vertex counts disagree: ' + identifier)
            item['type'] = job['type']
            model['properties'][job['label']][job['property']] = item
        for node in schema['vertex_types']:
            label, total = node['type_name'], vertices[node['type_name']]['count']
            properties = {p['property_name']: p for p in node.get('properties', [])}
            for key in node.get('primary_keys', []):
                model['properties'][label][key] = {'count': total, 'ndv': total, 'nulls': 0,
                    'type': property_type(properties[key]['property_type']), 'source': 'declared_primary_key_and_observed_vertex_count'}
        statistics['vertex_type_statistics'] = list(vertices.values())
        statistics['total_vertex_count'] = sum(v['count'] for v in vertices.values())
        statistics['total_edge_count'] = sum(e['count'] for e in edges.values())
        statistics['selection_statistics'] = model
        guard.verify(full=True)
        if runtime.snapshot(source) != before: raise ValueError('Source changed during statistics collection')
        save(output / 'statistics.json', statistics)
        provenance.update(status='completed', source_unchanged=True,
                          statistics_sha256=sha(output / 'statistics.json'), property_count=sum(map(len, model['properties'].values())))
        save(output / 'provenance.json', provenance)
    except Exception as error:
        save(output / 'provenance.json', {**provenance, 'status': 'failed', 'error': str(error),
                                        'source_unchanged': runtime.snapshot(source) == before})
        raise
    finally:
        guard.verify(full=True)
        if runtime.snapshot(source) != before: raise ValueError('Source changed during statistics collection')
    print({'status': 'completed', 'queries': len(jobs)}, flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--previous', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--max-queries', type=int, default=512)
    parser.add_argument('--max-rows', type=int, default=100000)
    parser.add_argument('--timeout-seconds', type=float, default=600)
    args = parser.parse_args()
    collect(args.previous, args.output, max_queries=args.max_queries,
            max_rows=args.max_rows, timeout_seconds=args.timeout_seconds)
