"""Freeze runtime collection resources from existing source-graph metadata.

This does not estimate, select, inspect rewrite winners, or consume latencies.
"""
import hashlib
import json
from pathlib import Path
from myscripts.statistics_collection_options import DEFAULTS, LEGACY_FIELDS, canonical_limits

def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Duplicate source statistics field: ' + key)
        result[key] = value
    return result

def source_policy(source):
    path = (Path(source) / 'prepare/statistics.json').resolve()
    raw = path.read_bytes()
    stats = json.loads(raw, object_pairs_hook=_unique_object)
    degree = stats['degree_statistics']
    if (type(degree.get('version')) is not int or degree.get('version') != 1 or degree.get('scope') !=
            'visible_typed_directed_endpoint_degrees' or
            set(degree.get('collection_budget', {})) not in (set(DEFAULTS), LEGACY_FIELDS)):
        raise ValueError('Source statistics must record the full typed collection budget')
    # Validate both schemas, but preserve an archived policy's exact three-key
    # representation. The two newly optional resources default to disabled
    # property scanning and never rewrite a frozen publication in place.
    canonical_limits(degree['collection_budget'])
    return {'policy': 'same_frozen_source_collection_budget_for_every_runtime_catalog_v1',
            'source_statistics': str(path),
            'source_statistics_sha256': hashlib.sha256(raw).hexdigest(),
            'limits': dict(degree['collection_budget']),
            'source_complete': degree.get('complete'),
            'derived_statistics_completeness_claimed': False}

def verify_policy(policy):
    path = Path(policy['source_statistics'])
    if (hashlib.sha256(path.read_bytes()).hexdigest() != policy['source_statistics_sha256'] or
            source_policy(path.parent.parent) != policy):
        raise ValueError('Frozen runtime statistics source changed')
    return canonical_limits(policy['limits'])


def verify_runtime_options(config, request, result):
    """Check actual jobs/results against the one frozen source collection policy."""
    key = 'statistics_collection_limits'
    if key not in config and 'runtime_statistics_policy' not in config:
        if key in request or key in result:
            raise ValueError('Unconfigured runtime statistics collection policy')
        return
    limits = verify_policy(config['runtime_statistics_policy'])
    for name, value in (('configuration', config), ('request', request), ('result', result)):
        options = value.get(key)
        if (not isinstance(options, dict) or set(options) not in (set(DEFAULTS), LEGACY_FIELDS) or
                canonical_limits(options) != limits):
            raise ValueError('Runtime statistics policy differs in ' + name)
