"""Contract for pricing complete requests after normal execution preparation.

This contract is intentionally separate from candidate source/shape metadata.
Those metadata queries need not be executable requests and must not silently
inherit the selection-cost policy.
"""
from .index_execution_costs import execution_job


VERSION = 'complete-request-execution-preparation-v1'
STAGE = 'execution_preparation'


def provenance():
    return {'version': VERSION, 'logical_plan_stage': STAGE,
            'scope': 'all_complete_baselines_and_alternatives',
            'before_optimizer_costs_allowed': False}


def cost_job(job, owner=None, statistics=None):
    """Bind an explicitly supplied parameter context and require optimized plans.

    Missing request parameters remain an error, rather than giving a template
    a pre-optimizer price that cannot be compared with executable alternatives.
    The executable template and candidate metadata remain unchanged.
    """
    statistics = dict(statistics or {})
    statistics['selection_statistics'] = {
        **statistics.get('selection_statistics', {}), 'execution_plan_model': True}
    result = execution_job(job, owner, statistics)
    if result.get('execution_plan') is not True:
        raise ValueError('Complete-request costing requires bound parameter values: '
                         + str(job.get('id', owner)))
    result['cost_preparation_version'] = VERSION
    if statistics['selection_statistics'].get('cost_model_version') == 'physical-work-v1':
        result['physical_features'] = True
    return result


def validate(jobs, result, *, allow_partial=False):
    """Reject old plan stages even when their work values and IDs look valid."""
    requested = {job['id']: job for job in jobs}
    if len(requested) != len(jobs):
        raise ValueError('Complete-request planner job IDs must be unique')
    if any(job.get('execution_plan') is not True
           or job.get('cost_preparation_version') != VERSION for job in jobs):
        raise ValueError('Complete-request cost preparation contract is missing or stale')
    rows = result.get('queries', [])
    ids = [row.get('id') for row in rows]
    if len(ids) != len(set(ids)) or not set(ids) <= set(requested):
        raise ValueError('Complete-request planner output IDs do not match requested jobs')
    if not allow_partial and (result.get('complete') is not True
                              or set(ids) != set(requested)
                              or any(row.get('ok') is not True for row in rows)):
        raise ValueError('Incomplete or unsuccessful complete-request cost preparation')
    for row in rows:
        if row.get('ok') is True and row.get('logical_plan_stage') != STAGE:
            raise ValueError('Complete-request costs require execution_preparation, '
                             'not before_optimizer; reprice: ' + row['id'])
    # Also check actual builder traces when the selected model requires them.
    from .estimate_bi_index_costs import validate_probe_preparation
    validate_probe_preparation({'queries': jobs}, result)
    return result
