"""Opt-in costing of fixed requests through normal query preparation."""
import copy
import hashlib

from .index_execution_boundaries import preserve_match_boundaries
from .index_runtime_workload import bind_query_parameters

BOUNDARY_RULE = 'identity_projection_between_mandatory_matches_v1'


def normalize_read(cypher, rule=None):
    """Apply the same declared planning rule to indexed reads and fallbacks."""
    if rule is None:
        return cypher
    if rule != BOUNDARY_RULE:
        raise ValueError('Unknown whole-workload read boundary rule: ' + str(rule))
    return preserve_match_boundaries(cypher)


def prepare_native_boundaries(prepared, statistics):
    config = statistics.get('selection_statistics', {})
    if not config.get('execution_plan_model'):
        return
    for kind in ('jobs', 'diagnostic_jobs'):
        for job in prepared.get(kind, []):
            original = job['cypher']
            job['cypher'] = preserve_match_boundaries(original)
            job['execution_boundary_rule'] = BOUNDARY_RULE
            job['pre_boundary_cypher_sha256'] = hashlib.sha256(original.encode()).hexdigest()
    prepared['execution_planning'] = {
        'logical_plan_stage': 'execution_preparation',
        'parameter_context': 'declared_fixed_request_values',
        'boundary_rule': BOUNDARY_RULE,
        'uses_query_latencies': False,
    }


def execution_job(job, owner, statistics):
    """Return a bound metadata job; retain parameterized executable templates."""
    config = statistics.get('selection_statistics', {})
    if not config.get('execution_plan_model'):
        return job
    result = copy.deepcopy(job)
    rule = config.get('all_read_boundary_rule')
    result['cypher'] = normalize_read(result['cypher'], rule)
    if rule:
        result['execution_boundary_rule'] = rule
    params = config.get('query_parameters', {}).get(owner)
    if result.get('parameter_types') and params is None:
        # This is explicit for excluded/unprofiled requests, not an invented
        # NULL assignment. Their scope remains visible in metadata evidence.
        result['execution_plan'] = False
        result['execution_plan_fallback'] = 'no_fixed_parameter_context'
        return result
    spec = dict(config.get('query_parameter_specs', {}).get(owner, {}),
                parameter_types=result.get('parameter_types', {}))
    result['cypher'] = bind_query_parameters(result['cypher'], spec, params or {})
    result['bound_parameter_types'] = result.pop('parameter_types', {})
    result['execution_plan'] = True
    return result
