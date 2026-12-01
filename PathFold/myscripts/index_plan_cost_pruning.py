"""Exact nonnegative-cost lower bounds for one fixed plan per shared query.

This can discard a complete plan on its declared weighted training support.
It is not valid for parameter-adaptive plans or a subsequently smaller support.
Unknown execution costs stay unknown; their nonnegativity is only a lower bound.
"""
from fractions import Fraction
import json
from pathlib import Path

if __package__:
    from .index_runtime_batches import dump
else:
    from index_runtime_batches import dump


PRUNING_POLICY = {
    'policy': 'fixed_shared_plan_nonnegative_cost_lower_bound_v1',
    'execution_policy': 'One fixed complete plan per shared query on the full declared weighted training support',
    'prune_when': 'Sum of successful validated measured weighted costs >= complete weighted baseline cost',
    'cost_assumption': 'Every complete execution cost is nonnegative; unknown costs remain unknown, never priced as zero',
    'scope': 'Finite supplied training cost model; no runtime worst-case or holdout guarantee',
    'unsupported': ['parameter-adaptive plan choice', 'changed or reduced support or weights', 'online producer pipelines'],
}


def register_plan_pruning_policy(folder, enabled):
    path = Path(folder) / 'plan-pruning-policy.json'
    if not enabled:
        if path.exists():
            raise ValueError('Existing plan pruning policy requires --prune-baseline-dominated-plans')
        return None
    if path.exists():
        if json.loads(path.read_text()) != PRUNING_POLICY:
            raise ValueError('Existing plan pruning policy differs; use a new output directory')
    else:
        dump(path, PRUNING_POLICY)
    return dict(PRUNING_POLICY)


def nonnegative(value):
    value = Fraction(str(value))
    if value < 0:
        raise ValueError('Plan cost pruning requires nonnegative costs and weights')
    return value


class SharedPlanCostPruner:
    def __init__(self, queries, plans, baseline_seconds):
        self.groups, self.plans = {}, {}
        for query in queries:
            shared = query['shared_query_id']
            group = self.groups.setdefault(shared, {'support': {}, 'pipeline': False})
            qid = query['id']
            if qid in group['support']:
                raise ValueError('Duplicate query in plan pruning support: ' + qid)
            weight = sum((nonnegative(entry['count']) for entry in query['executions']), Fraction())
            group['support'][qid] = weight
            group['pipeline'] |= bool(query.get('computation_source_query_ids'))
        for group in self.groups.values():
            group['missing_baselines'] = [qid for qid in group['support'] if qid not in baseline_seconds]
            group['baseline_seconds'] = {qid: nonnegative(baseline_seconds[qid]) for qid in group['support'] if qid in baseline_seconds}
            group['enabled'] = not group['missing_baselines'] and not group['pipeline']
            group['baseline_total'] = (sum((weight * group['baseline_seconds'][qid]
                for qid, weight in group['support'].items()), Fraction()) if group['enabled'] else None)
        for plan in plans:
            if plan['id'] in self.plans:
                raise ValueError('Duplicate complete plan identity')
            self.plans[plan['id']] = {'shared': plan['query_id'], 'measured': {}, 'unknown': {}, 'skipped': []}

    def observe(self, plan_id, query_id, seconds=None, *, reason=None):
        plan = self.plans[plan_id]
        group = self.groups.get(plan['shared'])
        if group is None or query_id not in group['support']:
            raise ValueError('Plan observation is outside its declared shared support')
        if seconds is None:
            if query_id in plan['measured']:
                raise ValueError('Successful plan observation cannot become unknown')
            plan['unknown'][query_id] = reason or 'Execution cost remains unknown'
            return
        seconds = nonnegative(seconds)
        if query_id in plan['unknown'] or (query_id in plan['measured'] and plan['measured'][query_id] != seconds):
            raise ValueError('Plan observation changed during lower-bound evaluation')
        plan['measured'][query_id] = seconds

    def dominated(self, plan_id):
        plan = self.plans[plan_id]
        group = self.groups.get(plan['shared'])
        if not group or not group['enabled']:
            return False
        lower = sum((group['support'][qid] * value for qid, value in plan['measured'].items()), Fraction())
        return lower >= group['baseline_total']

    def skip(self, plan_id, query_ids):
        if not self.dominated(plan_id):
            raise ValueError('Cannot skip a plan without a complete-baseline dominance proof')
        plan = self.plans[plan_id]
        support = self.groups[plan['shared']]['support']
        for qid in query_ids:
            if qid not in support or qid in plan['measured'] or qid in plan['unknown']:
                raise ValueError('Skipped instance is outside support or already observed')
            if qid not in plan['skipped']:
                plan['skipped'].append(qid)

    def report(self):
        certificates, remaining = [], []
        for pid, plan in self.plans.items():
            group = self.groups.get(plan['shared'])
            if self.dominated(pid):
                lower = sum((group['support'][qid] * cost for qid, cost in plan['measured'].items()), Fraction())
                certificates.append({'plan_id': pid, 'shared_query_id': plan['shared'],
                    'support': [{'query_id': qid, 'history_count': str(weight),
                                 'baseline_seconds': str(group['baseline_seconds'][qid])}
                                for qid, weight in group['support'].items()],
                    'baseline_weighted_seconds': str(group['baseline_total']),
                    'measured': [{'query_id': qid, 'history_count': str(group['support'][qid]), 'seconds': str(cost)}
                                 for qid, cost in plan['measured'].items()],
                    'measured_weighted_seconds_lower_bound': str(lower),
                    'comparison': '>=', 'excluded_unmeasured_ids': list(plan['skipped']),
                    'unknown_observations': dict(plan['unknown']),
                    'policy_restriction': PRUNING_POLICY['execution_policy'],
                    'cost_claim': 'Partial observed weighted sum is already at least free baseline; omitted nonnegative costs are not imputed'})
            else:
                remaining.append({'plan_id': pid, 'shared_query_id': plan['shared'],
                    'measured_instances': len(plan['measured']), 'unknown_observations': dict(plan['unknown']),
                    'pruning_enabled': bool(group and group['enabled']),
                    'missing_baselines': group['missing_baselines'] if group else [],
                    'pipeline': bool(group and group['pipeline'])})
        return {'policy': PRUNING_POLICY, 'certificates': certificates, 'other_plans': remaining,
                'dominated_plans': len(certificates),
                'skipped_parameter_plan_executions': sum(len(row['excluded_unmeasured_ids']) for row in certificates),
                'unknown_costs_imputed': False}


def measure_fixed_shared_plans(pruner, plan_entries, measure, validate, *, batch_size, progress=None):
    """Measure plans in declaration order and their instances in request order.

    The measurement callback owns execution and its normal immutable caches.
    Batches can overshoot the lower bound by at most batch_size - 1 instances.
    """
    if batch_size < 1:
        raise ValueError('Plan measurement batch size must be positive')
    results = {}
    for pid, entries in plan_entries.items():
        for start in range(0, len(entries), batch_size):
            if pruner.dominated(pid):
                pruner.skip(pid, [entry['query_id'] for entry in entries[start:]])
                if progress:
                    progress(pruner, pid)
                break
            chunk = entries[start:start + batch_size]
            observed = measure(chunk)
            if set(observed) != {entry['stem'] for entry in chunk}:
                raise ValueError('Plan measurement returned a different set of parameter instances')
            results.update(observed)
            for entry in chunk:
                try:
                    seconds = validate(entry, observed[entry['stem']])
                except (ValueError, KeyError, TypeError) as error:
                    pruner.observe(pid, entry['query_id'], reason=str(error))
                else:
                    pruner.observe(pid, entry['query_id'], seconds)
            if progress:
                progress(pruner, pid)
    return results
