"""Typed resource options, independent of query/selection/latency."""
DEFAULTS = {'vertex_slots': 20_000_000, 'edge_visits': 25_000_000,
            'pair_vertex_visits': 40_000_000, 'property_vertex_visits': 0,
            'property_max_distinct_values': 65_536}
LEGACY_FIELDS = {'vertex_slots', 'edge_visits', 'pair_vertex_visits'}
MAX_UINT64 = (1 << 64) - 1

def canonical_limits(value):
    if value is None:
        return None
    if not isinstance(value, dict) or value.keys() - DEFAULTS.keys():
        raise ValueError('statistics_collection_limits must contain only known budget fields')
    if any(isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= MAX_UINT64
           for v in value.values()):
        raise ValueError('statistics_collection_limits values must be uint64 integers')
    return {**DEFAULTS, **value}

def job_fields(value):
    limits = canonical_limits(value)
    return {} if limits is None else {'statistics_collection_limits': limits}
