"""Cost actual builder spans, with independently collected physical stage counts.

This is an opt-in, deliberately partial model. Missing stage observations,
opaque nested pipelines and unsupported operators are unknown, never zero or a
logical-row-work fallback. Counts belong to a physical signature and the exact
bound query. Evaluation timings are neither accepted nor used as coefficients.
"""
from __future__ import annotations

import hashlib
import json
from fractions import Fraction

MODEL_VERSION = 'physical-work-v1'
FEATURE_VERSION = 'physical-build-trace-v1'
COST_UNIT = 'estimated_physical_work'
COEFFICIENT_VERSION = 'basic-operations-v1'
# One scalar operation, or eight bytes transferred, is one abstract work unit.
# This is an algorithmic accounting convention, not a hardware calibration.
COEFFICIENTS = {name: Fraction(1) for name in (
    'rows_visited', 'edges_visited', 'key_lookups', 'predicate_evaluations',
    'expression_evaluations', 'hash_insertions', 'hash_probes', 'group_states',
    'counter_updates', 'sort_comparisons')}
COEFFICIENTS.update(bytes_read=Fraction(1, 8), intermediate_bytes_written=Fraction(1, 8))


class UnknownPhysicalCost(ValueError):
    """A physical plan cannot yet be priced in this model's common unit."""


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'),
                                    ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def physical_signature(trace):
    # Plan-scoped node indices are meaningful only together with the full plan.
    return fingerprint(trace)


def query_fingerprint(cypher):
    return hashlib.sha256(cypher.encode()).hexdigest()


def statistics_fingerprint(stats):
    """Bind observations to all non-physical statistics and the typed parameters."""
    selection = {k: v for k, v in stats.selection_statistics.items()
                 if k not in ('physical_stage_statistics', 'cost_model_version')}
    return fingerprint({'vertices': stats.vertices,
                        'edges': sorted((list(key), value) for key, value in stats.edges.items()),
                        'selection_statistics': selection,
                        'parameter_values': getattr(stats, 'parameter_values', {})})


def _number(row, name):
    value = row.get(name)
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise UnknownPhysicalCost('Missing/non-numeric physical stage statistic: ' + name)
    try:
        result = Fraction(str(value))
    except (ValueError, ZeroDivisionError):
        raise UnknownPhysicalCost('Invalid physical stage statistic: ' + name) from None
    if result < 0:
        raise UnknownPhysicalCost('Negative physical stage statistic: ' + name)
    return result


def _type_width(name):
    # Fixed logical payload accounting; not allocator/RSS or elapsed time.
    widths = {'BOOL': 1, 'BOOLEAN': 1, 'INT8': 1, 'UINT8': 1, 'INT16': 2,
              'UINT16': 2, 'INT32': 4, 'UINT32': 4, 'FLOAT': 4, 'DATE': 4,
              'INT64': 8, 'UINT64': 8, 'DOUBLE': 8, 'TIMESTAMP_MS': 8,
              'TIMESTAMP': 8, 'VERTEX': 16}
    if name.upper() not in widths:
        raise UnknownPhysicalCost('Unknown physical payload width: ' + name)
    return widths[name.upper()]


def _automatic_observations(trace, cypher, stats):
    """Exact cardinalities for a small structural subset; no text/ID heuristics.

    A full unfiltered scan followed by direct scalar-property projections,
    identity mappings, literal limits and sink has metadata-provable row counts.
    Unsupported expressions or filters stop this path instead of inventing NDVs.
    """
    stages, rows = {}, 0
    priors = ['logical_payload_widths_v1; vertex_reference=16 bytes; excludes allocator overhead',
              'scan visits use live vertex counts; storage holes/capacity are not exported']
    for position, entry in enumerate(trace.get('operators', [])):
        name, features = entry['operator'], entry.get('features', {})
        row = {'operator': name, 'consumed_node_ids': entry['consumed_node_ids'], 'input_rows': rows}
        if entry.get('has_opaque_nested_pipeline') is not False:
            raise UnknownPhysicalCost('Automatic physical statistics: opaque nested pipeline ' + name)
        if name == 'ScanWithGPredOpr':
            labels = features.get('scan_domains')
            if (features.get('has_scan_predicate') is not False
                    or features.get('has_index_predicate') is not False
                    or not labels or len(labels) != len(set(labels))
                    or any(label not in stats.vertices for label in labels)):
                raise UnknownPhysicalCost('Automatic physical statistics require an unfiltered typed scan')
            rows = sum(stats.vertices[label] for label in labels)
            width = sum(_type_width(slot['type']) for slot in entry.get('output_slots', []))
            row.update(rows_visited=rows, key_lookups=0, predicate_evaluations=0,
                       bytes_read=rows, output_bytes=rows * width)
        elif name == 'ProjectOpr':
            mappings = features.get('project_mappings')
            if not isinstance(mappings, list):
                raise UnknownPhysicalCost('Automatic physical statistics require project mappings')
            input_slots = {slot['slot']: slot['type'] for slot in entry.get('input_slots', [])}
            output_slots = {slot['slot']: slot['type'] for slot in entry.get('output_slots', [])}
            properties, width = 0, 0
            for mapping in mappings:
                operations = mapping.get('expr', {}).get('operators', [])
                if len(operations) != 1 or 'var' not in operations[0]:
                    raise UnknownPhysicalCost('Automatic physical statistics require direct variable projections')
                variable = operations[0]['var']
                tag = variable.get('tag', {}).get('id')
                # Protobuf JSON encodes google.protobuf.Int32Value as a scalar.
                alias = mapping.get('alias', 0)
                if tag not in input_slots or alias not in output_slots:
                    raise UnknownPhysicalCost('Project variable binding is unknown')
                if 'property' in variable:
                    if input_slots[tag].upper() != 'VERTEX' or 'key' not in variable['property']:
                        raise UnknownPhysicalCost('Automatic physical statistics require direct vertex properties')
                    properties += 1
                    width += _type_width(output_slots[alias])
            row.update(rows_visited=rows if properties else 0,
                       expression_evaluations=rows * properties,
                       property_lookups=rows * properties, bytes_read=rows * width,
                       output_bytes=rows * width)
        elif name == 'LimitOpr':
            lower, upper = features.get('lower'), features.get('upper')
            if type(lower) is not int or type(upper) is not int or lower > upper:
                raise UnknownPhysicalCost('Automatic physical statistics require a literal LIMIT range')
            old_rows, rows = rows, max(0, min(rows, upper) - lower)
            width = sum(_type_width(slot['type']) for slot in entry.get('output_slots', []))
            row.update(rows_visited=rows if rows != old_rows else 0,
                       output_bytes=rows * (width + 8) if rows != old_rows else 0)
        elif name == 'SinkOpr':
            # Sink only sets the output tag list; it does not iterate rows.
            row.update(output_bytes=0)
        elif name == 'DummySourceOpr':
            rows = 1
            row.update(input_rows=0, output_bytes=4)
        else:
            raise UnknownPhysicalCost('Automatic physical stage statistics unsupported for ' + name)
        row['output_rows'] = rows
        stages[str(position)] = row
    return {'physical_signature': physical_signature(trace), 'query_sha256': query_fingerprint(cypher),
            'statistics_fingerprint': statistics_fingerprint(stats),
            'dataset_fingerprint': stats.selection_statistics.get('dataset_fingerprint') or
                                   'metadata-counts:' + statistics_fingerprint(stats),
            'method': 'structural_scan_projection_limit_v1', 'priors': priors, 'stages': stages}


def _features(entry, observation):
    """Charge one actual builder span once, using its algorithm's operations."""
    name, settings = entry['operator'], entry.get('features', {})
    n = lambda key: _number(observation, key)
    if entry.get('has_opaque_nested_pipeline') is not False:
        raise UnknownPhysicalCost('Nested pipeline coverage is unknown for ' + name)
    output = n('output_rows')
    if name == 'FilteredNeighborPairCountOpr':
        if settings.get('materializes_expanded_rows') is not False:
            raise UnknownPhysicalCost('Fused count materialization contract is missing')
        targets, inputs, updates = n('target_domain_rows'), n('input_rows'), n('counter_updates')
        features = dict(predicate_evaluations=targets, rows_visited=inputs,
                        edges_visited=n('edges_visited'), counter_updates=updates,
                        bytes_read=n('bytes_read'),
                        intermediate_bytes_written=n('output_bytes') + targets)
        if settings.get('rollup') is True:
            features.update(hash_probes=inputs, hash_insertions=n('owner_groups'),
                            group_states=n('owner_groups'))
        elif settings.get('rollup') is False:
            if output > updates:
                raise UnknownPhysicalCost('Pair groups cannot exceed successful counter updates')
            features.update(hash_probes=updates, hash_insertions=output, group_states=output)
        else:
            raise UnknownPhysicalCost('Unknown fused count rollup mode')
        return output, features, []
    if name in ('ProjectOrderByOprBeta', 'OrderByOpr'):
        inputs = n('input_rows')
        # Actual TopN dispatch also depends on runtime column optionality and
        # storage property capability. Do not infer it from a numeric type.
        strategy = observation.get('sort_strategy')
        if strategy not in ('general_sort', 'numeric_topn'):
            raise UnknownPhysicalCost('Sort runtime strategy is unverified')
        if not observation.get('runtime_capability_proof'):
            raise UnknownPhysicalCost('Sort requires runtime capability proof')
        if output > inputs:
            raise UnknownPhysicalCost('Sort output exceeds input')
        if 'upper' in settings and output > settings['upper']:
            raise UnknownPhysicalCost('Sort output exceeds LIMIT upper bound')
        # Ties and retained rows may exceed K before the final ordering; count
        # actual/estimated comparisons, rather than silently assuming K rows.
        return output, dict(rows_visited=inputs, sort_comparisons=n('sort_comparisons'),
                            expression_evaluations=n('expression_evaluations'),
                            bytes_read=n('bytes_read'),
                            intermediate_bytes_written=n('output_bytes')), []
    if name == 'ProjectOpr':
        if output != n('input_rows'):
            raise UnknownPhysicalCost('Project cardinality is not preserving')
        return output, dict(rows_visited=n('rows_visited'),
                            expression_evaluations=n('expression_evaluations'),
                            key_lookups=n('property_lookups'), bytes_read=n('bytes_read'),
                            intermediate_bytes_written=n('output_bytes')), []
    if name in ('ScanWithGPredOpr', 'ScanWithSPredOpr', 'FilterOidsGPredOpr',
                'LookupVerticesByColumnOpr'):
        return output, dict(rows_visited=n('rows_visited'), key_lookups=n('key_lookups'),
                            predicate_evaluations=n('predicate_evaluations'),
                            bytes_read=n('bytes_read'),
                            intermediate_bytes_written=n('output_bytes')), []
    if name in ('EdgeExpandVOpr', 'EdgeExpandEOpr', 'GetVFromEdgesOpr'):
        return output, dict(rows_visited=n('input_rows'), edges_visited=n('edges_visited'),
                            predicate_evaluations=n('predicate_evaluations'),
                            key_lookups=n('key_lookups'), bytes_read=n('bytes_read'),
                            intermediate_bytes_written=n('output_bytes')), []
    if name in ('SelectOpr', 'SelectIdNeOpr'):
        if output > n('input_rows'):
            raise UnknownPhysicalCost('Filter output exceeds input')
        return output, dict(rows_visited=n('input_rows'),
                            predicate_evaluations=n('predicate_evaluations'),
                            bytes_read=n('bytes_read'),
                            intermediate_bytes_written=n('output_bytes')), []
    if name == 'SinkOpr':
        if output != n('input_rows'):
            raise UnknownPhysicalCost('Sink cardinality is not preserving')
        return output, dict(rows_visited=Fraction(0),
                            intermediate_bytes_written=Fraction(0)), []
    if name in ('LimitOpr', 'DummySourceOpr'):
        if name == 'LimitOpr' and output > n('input_rows'):
            raise UnknownPhysicalCost('Limit output exceeds input')
        return output, dict(rows_visited=n('rows_visited') if name == 'LimitOpr' else Fraction(0),
                            intermediate_bytes_written=n('output_bytes')), []
    raise UnknownPhysicalCost('Unsupported physical operator: ' + name)


def estimate(plan, cypher, stats, candidate=None):
    if not plan.get('ok'):
        raise UnknownPhysicalCost(plan.get('error', 'Physical plan missing'))
    trace = plan.get('physical_features', {})
    if (trace.get('version') != FEATURE_VERSION or trace.get('complete') is not True
            or trace.get('source') != 'successful_operator_builders'
            or trace.get('executes_queries') is not False
            or trace.get('scope') != 'top_level_pipeline'):
        raise UnknownPhysicalCost('A complete actual-builder physical trace is required')
    signature = physical_signature(trace)
    observations = stats.selection_statistics.get('physical_stage_statistics', {}).get(signature)
    if observations is None:
        observations = _automatic_observations(trace, cypher, stats)
    if not isinstance(observations, dict):
        raise UnknownPhysicalCost('Invalid physical stage statistics for signature ' + signature)
    expected = {'physical_signature': signature, 'query_sha256': query_fingerprint(cypher),
                'statistics_fingerprint': statistics_fingerprint(stats)}
    for key, value in expected.items():
        if observations.get(key) != value:
            raise UnknownPhysicalCost('Physical statistics provenance mismatch: ' + key)
    if not observations.get('dataset_fingerprint') or not observations.get('method'):
        raise UnknownPhysicalCost('Physical statistics require dataset and collection method')
    declared_dataset = stats.selection_statistics.get('dataset_fingerprint')
    if declared_dataset is not None and observations['dataset_fingerprint'] != declared_dataset:
        raise UnknownPhysicalCost('Physical statistics provenance mismatch: dataset_fingerprint')
    entries = trace.get('operators', [])
    covered, stages, counts = set(), [], {}
    total, output = Fraction(0), Fraction(0)
    for position, entry in enumerate(entries):
        nodes = entry.get('consumed_node_ids', [])
        if (not nodes or any(type(node) is not int or node < 0 for node in nodes)
                or len(nodes) != len(set(nodes)) or covered.intersection(nodes)):
            raise UnknownPhysicalCost('Overlapping or invalid physical builder spans')
        covered.update(nodes)
        observation = observations.get('stages', {}).get(str(position))
        if (not isinstance(observation, dict) or observation.get('operator') != entry['operator']
                or observation.get('consumed_node_ids') != nodes):
            raise UnknownPhysicalCost('Missing/mismatched physical stage: ' + str(position))
        if position and _number(observation, 'input_rows') != output:
            raise UnknownPhysicalCost('Physical stage input cardinality does not match previous output: ' + str(position))
        output, features, priors = _features(entry, observation)
        own = sum((COEFFICIENTS[key] * amount for key, amount in features.items()), Fraction(0))
        stages.append({'operator': entry['operator'], 'consumed_node_ids': nodes,
                       'features': {key: str(value) for key, value in features.items()},
                       'cost': str(own), 'priors': priors})
        total += own
        counts[entry['operator']] = counts.get(entry['operator'], 0) + 1
    node_count = trace.get('node_count')
    if type(node_count) is not int or node_count < 0 or covered != set(range(node_count)):
        raise UnknownPhysicalCost('Physical trace does not cover every plan node')
    if set(observations.get('stages', {})) != {str(i) for i in range(len(entries))}:
        raise UnknownPhysicalCost('Unmatched physical stage statistics')
    return {'work': -(-total.numerator // total.denominator),
            'rows': -(-output.numerator // output.denominator),
            'model_version': MODEL_VERSION, 'cost_model': MODEL_VERSION,
            'cost_unit': COST_UNIT, 'coefficient_version': COEFFICIENT_VERSION,
            'coefficients': {key: str(value) for key, value in COEFFICIENTS.items()},
            'physical_signature': signature, 'physical_stages': stages,
            'statistics_provenance': {key: value for key, value in observations.items() if key != 'stages'},
            'unknown': [], 'supports_time_prediction': False, 'operator_counts': counts,
            'raw_planner_cost': plan.get('cost'), 'raw_planner_rows': plan.get('cardinality'),
            'cardinality_corrections': []}


def price_probe(job, result, stats):
    """Price all requested complete plans, retaining every unsupported result."""
    requested = job.get('queries', [])
    plans = result.get('queries', [])
    if (len({row['id'] for row in requested}) != len(requested)
            or len({row['id'] for row in plans}) != len(plans)):
        raise ValueError('Duplicate query IDs in physical diagnostic input')
    by_id = {row['id']: row for row in plans}
    unexpected = set(by_id) - {row['id'] for row in requested}
    if unexpected:
        raise ValueError('Unexpected query IDs in physical diagnostic output: ' + ', '.join(sorted(unexpected)))
    rows = []
    for query in requested:
        try:
            value = estimate(by_id.get(query['id'], {}), query['cypher'], stats.for_query(query['id']))
            rows.append(dict(value, id=query['id'], status='estimated'))
        except ValueError as error:
            rows.append({'id': query['id'], 'status': 'unknown', 'reason': str(error)})
    return {'model_version': MODEL_VERSION, 'cost_unit': COST_UNIT,
            'feature_version': FEATURE_VERSION, 'coefficient_version': COEFFICIENT_VERSION,
            'complete': result.get('complete') is True and all(row['status'] == 'estimated' for row in rows),
            'requested': len(rows), 'estimated': sum(row['status'] == 'estimated' for row in rows),
            'supports_time_prediction': False, 'queries': rows}


def main():
    import argparse
    from pathlib import Path
    from myscripts.estimate_bi_index_costs import Statistics
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--prepared', required=True, help='Metadata probe input JSON')
    parser.add_argument('--planned', required=True, help='Metadata probe output JSON with actual builder traces')
    parser.add_argument('--statistics', required=True)
    parser.add_argument('--output', required=True)
    args = parser.parse_args()
    read = lambda path: json.loads(Path(path).read_text())
    report = price_probe(read(args.prepared), read(args.planned), Statistics(read(args.statistics)))
    Path(args.output).write_text(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + '\n')


if __name__ == '__main__':
    main()
