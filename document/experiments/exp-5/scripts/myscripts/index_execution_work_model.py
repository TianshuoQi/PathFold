"""Use the production planner's execution-work score without a Python fallback."""
import copy
from collections import Counter


MODEL_VERSION = 'execution-work-v2'
SUPPORTED_MODELS = frozenset(('execution-work-v1', MODEL_VERSION))
COST_UNIT = 'estimated_execution_work'


def validated_work(score, logical_plan_stage, model_version=MODEL_VERSION):
    """Validate the shared score independently of optional cardinality output."""
    if (model_version not in SUPPORTED_MODELS or not isinstance(score, dict) or score.get('model') != model_version
            or score.get('unit') != COST_UNIT
            or score.get('stage') != 'execution_preparation'
            or logical_plan_stage != 'execution_preparation'):
        raise ValueError(str(model_version) + ' requires the matching production execution_cost '
                         'from execution_preparation; rebuild and reprice')
    if score.get('supported') is not True:
        raise ValueError('Production execution cost is unknown: '
                         + str(score.get('reason', 'unsupported plan')))
    work = score.get('work')
    if isinstance(work, bool) or not isinstance(work, int) or not 0 <= work < 2**64:
        raise ValueError('Production execution cost must be a nonnegative uint64')
    return work


def estimate(plan, cypher, stats, candidate=None):
    if plan.get('ok') is not True:
        raise ValueError(plan.get('error', 'Planning failed or job missing'))
    score = plan.get('execution_cost')
    model_version = getattr(stats, 'selection_statistics', {}).get('cost_model_version', MODEL_VERSION)
    work = validated_work(score, plan.get('logical_plan_stage'), model_version)
    rows = plan.get('cardinality')
    if isinstance(rows, bool) or not isinstance(rows, int) or rows < 0:
        raise ValueError('Production execution cost requires a nonnegative output cardinality')
    operators = Counter()
    def visit(node):
        if node:
            operators[node['type']] += 1
            for child in node.get('children', []):
                visit(child)
    visit(plan.get('operators'))
    return {'work': work, 'rows': rows, 'cost_unit': COST_UNIT,
            'model_version': model_version, 'operator_counts': dict(operators),
            'execution_cost': copy.deepcopy(score),
            'logical_plan_stage': 'execution_preparation',
            'confidence': 'uncalibrated_production_execution_work',
            'runtime_measurements_used_for_selection': False}
