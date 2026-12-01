"""Query-rewrite cost selection using view-bundle marginal gains.

Public APIs accept only the plans model. The private model also understands
legacy additive inputs solely for the old myscripts compatibility entry point.
"""

import argparse
import copy
from fractions import Fraction
import heapq
import json
import math
from pathlib import Path

from .coverage import model_metadata, require_priced_input


_SCOPE = ("Supplied candidate set, complete plan alternatives, exact input costs, "
          "additive physical storage, nonnegative integer resources and costs, declared dependencies/conflicts; "
          "not a guarantee of actual runtime or of unenumerated configurations")


def _number(value, name, *, nonnegative=False, positive=False):
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a finite number")
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"{name} must be finite")
    try:
        result = Fraction(str(value)) if not isinstance(value, Fraction) else value
    except (ValueError, ZeroDivisionError, TypeError) as error:
        raise ValueError(f"{name} must be an exact finite number") from error
    if (nonnegative and result < 0) or (positive and result <= 0):
        raise ValueError(f"{name} must be {'positive' if positive else 'nonnegative'}")
    return result


def _integer(value, name):
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a nonnegative integer")
    return value


def _bits(mask):
    while mask:
        bit = mask & -mask
        yield bit.bit_length() - 1
        mask ^= bit


def _text(value):
    return str(value)


def _plan_scope(data):
    """Preserve evaluation coverage for direct API and CLI callers alike.

    A complete supported generator pass is not an exhaustive-rewrite proof.
    The richer evaluator summary is kept when supplied; bare problems get an
    explicit unknown scope rather than silently asserting complete generation.
    """
    universe = data.get("plan_universe")
    generation = data.get("plan_generation")
    if universe is not None and not isinstance(universe, dict):
        raise ValueError("plan_universe must be an object")
    if generation is not None and not isinstance(generation, dict):
        raise ValueError("plan_generation must be an object")
    universe = copy.deepcopy(universe or {})
    if generation is None:
        generation = universe.get("generation_coverage")
    coverage = copy.deepcopy(generation)
    universe.setdefault("generation_coverage", coverage)
    universe.setdefault("completeness", "not_declared" if coverage is None else "see_generation_coverage")
    flags, completeness = [], []
    if universe.get('truncated') is True or universe.get('completeness') == 'truncated':
        flags.append(True)
    if universe.get('complete') is False or universe.get('completeness') == 'partial':
        completeness.append(False)
    def inspect(value, raw=False):
        if isinstance(value, dict):
            for key, child in value.items():
                # These objects describe configuration, not coverage (for
                # example limits.complete enables a candidate family).
                if key in ('limits', 'input_limits', 'scope', 'exploration', 'counts', 'rejections'):
                    continue
                if key == 'upstream':
                    inspect(child, raw=True)
                    continue
                if key == "truncated" and isinstance(child, bool):
                    flags.append(child)
                # A prepared plan may be generated completely but await its
                # price. Keep actual search truncation authoritative, while
                # distinguishing that pre-pricing complete:false declaration.
                if (key == "complete" and isinstance(child, bool)
                        and not (raw and value.get('generation_complete') is True)):
                    completeness.append(child)
                if raw and key == 'generation_complete' and child is False:
                    completeness.append(False)
                inspect(child, raw=raw)
        elif isinstance(value, list):
            for child in value:
                inspect(child, raw=raw)
    inspect(coverage)
    inspect(universe.get("query_generation_coverage"))
    inspect(universe.get("candidate_generation_coverage"))
    inspect(data.get("candidate_generation"))
    if flags:
        universe["truncated"] = any(flags)
    if any(flags):
        universe["completeness"] = "truncated"
    elif False in completeness:
        universe["completeness"] = "partial"
    elif coverage and coverage.get("complete") is True:
        universe["completeness"] = "declared_complete_within_supported_scopes"
    if (isinstance(data.get('candidate_generation'), dict)
            and data['candidate_generation'].get('complete') is None
            and universe['completeness'] == 'declared_complete_within_supported_scopes'):
        universe['completeness'] = 'not_declared'
    if isinstance(data.get('coverage_summary'), dict):
        summary = copy.deepcopy(data['coverage_summary'])
        inspect(summary)
        universe.update(summary)
    # A cached/handwritten aggregate may narrow a claim, never erase adverse
    # evidence in the actual generator declarations.
    if any(flags):
        universe.update(completeness='truncated', truncated=True, complete=False)
    elif False in completeness:
        universe.update(completeness='partial', complete=False)
    elif (universe.get('complete') is True and
          ((isinstance(data.get('candidate_generation'), dict)
            and data['candidate_generation'].get('complete') is None)
           or coverage is None or coverage.get('complete') is None)):
        universe.update(completeness='not_declared', complete=None)
    for key in ('candidate_generation', 'cost_coverage'):
        if key in data:
            universe[key] = copy.deepcopy(data[key])
    universe["scope"] = "supplied_costed_complete_query_plans" if data.get("mode", "plans") == "plans" else "supplied_independent_additive_model"
    # This solver verifies a finite cost model, not a rewrite completeness proof.
    universe["global_rewrite_coverage_proven"] = False
    for key in ("supported_scopes", "unsupported_scopes"):
        universe.setdefault(key, copy.deepcopy(coverage.get(key, [])) if coverage else [])
    plans = [plan for query in data.get("queries", []) for plan in query.get("plans", [])]
    universe["listed_plan_count"] = len(plans)
    universe["multi_view_plan_count"] = sum(len(set(plan.get("explicit_views", []))) > 1 for plan in plans)
    universe["multi_required_candidate_plan_count"] = sum(len(set(plan.get("requires", []))) > 1 for plan in plans)
    universe["multiple_read_plan_count"] = sum(isinstance(plan.get("read_use_count"), int)
                                              and not isinstance(plan.get("read_use_count"), bool)
                                              and plan["read_use_count"] > 1 for plan in plans)
    return universe, coverage


class _Problem:
    def __init__(self, data):
        self.mode = data.get("mode", "plans")
        if self.mode not in ("plans", "independent"):
            raise ValueError("mode must be plans or independent")
        require_priced_input(data)
        self.metadata = model_metadata(data)
        self.plan_universe, self.plan_generation = _plan_scope(data)
        self.budget = _number(data["budget_bytes"], "budget_bytes", nonnegative=True)
        rows = data.get("candidates", [])
        if not isinstance(rows, list):
            raise ValueError("candidates must be a list")
        by_id = {}
        for row in rows:
            identifier = row.get("id")
            if not isinstance(identifier, str) or not identifier:
                raise ValueError("candidate id must be a nonempty string")
            if identifier in by_id:
                raise ValueError(f"duplicate candidate: {identifier}")
            by_id[identifier] = row
        self.ids = sorted(by_id)
        self.positions = {identifier: i for i, identifier in enumerate(self.ids)}
        self.n = len(self.ids)
        self.all = (1 << self.n) - 1
        limits = data.get("resource_limits", {})
        if not isinstance(limits, dict):
            raise ValueError("resource_limits must be an object")
        if any(not isinstance(name, str) or not name for name in limits):
            raise ValueError("resource names must be nonempty strings")
        self.resource_limits = {name: _integer(limits[name], "resource_limits." + name)
                                for name in sorted(limits)}
        self.resources = {name: [] for name in self.resource_limits}
        self.sizes, self.gains, self.maintenance, self.build = [], [], [], []
        self.prerequisites = []
        for identifier in self.ids:
            row = by_id[identifier]
            resources = row.get("resources", {})
            if not isinstance(resources, dict):
                raise ValueError(identifier + ".resources must be an object")
            if any(name not in self.resource_limits for name in resources):
                raise ValueError(identifier + ".resources contains an undeclared resource limit")
            for name in self.resource_limits:
                self.resources[name].append(_integer(resources.get(name, 0),
                    identifier + ".resources." + name))
            self.sizes.append(_number(row["size_bytes"], f"{identifier}.size_bytes", positive=True))
            if self.mode == "independent" and "gain" not in row:
                raise ValueError(f"{identifier}.gain is required in independent mode")
            self.gains.append(_number(row.get("gain", 0), f"{identifier}.gain"))
            self.maintenance.append(_number(row.get("maintenance_cost", 0),
                                            f"{identifier}.maintenance_cost", nonnegative=True))
            self.build.append(_number(row.get("build_cost", 0),
                                      f"{identifier}.build_cost", nonnegative=True))
            self.prerequisites.append(self.mask(row.get("requires", [])))
        self.costs = [m + b for m, b in zip(self.maintenance, self.build)]
        self.conflicts = [0] * self.n
        for pair in data.get("conflicts", []):
            if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                raise ValueError("each conflict must contain two candidate IDs")
            a, b = [self.positions[x] if x in self.positions else self._unknown(x) for x in pair]
            self.conflicts[a] |= 1 << b
            self.conflicts[b] |= 1 << a
        # Iterative topological processing also handles long prerequisite
        # chains without depending on Python's recursion limit.
        self.closures = [0] * self.n
        direct_dependents = [[] for _ in self.ids]
        indegree = [mask.bit_count() for mask in self.prerequisites]
        for i, prerequisites in enumerate(self.prerequisites):
            for prerequisite in _bits(prerequisites):
                direct_dependents[prerequisite].append(i)
        ready = [i for i, degree in enumerate(indegree) if not degree]
        heapq.heapify(ready)
        order = []
        while ready:
            i = heapq.heappop(ready)
            closure = 1 << i
            for prerequisite in _bits(self.prerequisites[i]):
                closure |= self.closures[prerequisite]
            self.closures[i] = closure
            order.append(i)
            for dependent in direct_dependents[i]:
                indegree[dependent] -= 1
                if not indegree[dependent]:
                    heapq.heappush(ready, dependent)
        if len(order) != self.n:
            raise ValueError("candidate dependency cycle")
        self.build_order = order
        self.dependents = [0] * self.n
        for i, closure in enumerate(self.closures):
            for prerequisite in _bits(closure):
                self.dependents[prerequisite] |= 1 << i
        self._prepare_feasibility()
        self.queries = []
        self._objective_gains = []
        self._objective_query_masks = []
        self._plans_requiring = [0] * self.n
        query_ids = set()
        for query in data.get("queries", []):
            identifier = query.get("id")
            if not isinstance(identifier, str) or not identifier or identifier in query_ids:
                raise ValueError("query IDs must be nonempty and unique")
            query_ids.add(identifier)
            frequency = _number(query.get("frequency", 1), f"{identifier}.frequency", nonnegative=True)
            baseline = _number(query["baseline_cost"], f"{identifier}.baseline_cost", nonnegative=True)
            plans, plan_ids = [], set()
            for j, plan in enumerate(query.get("plans", [])):
                plan_id = plan.get("id", f"plan-{j}")
                if not isinstance(plan_id, str) or not plan_id or plan_id in plan_ids:
                    raise ValueError(f"{identifier}: plan IDs must be nonempty and unique")
                plan_ids.add(plan_id)
                required = self.mask(plan.get("requires", []))
                if not required:
                    raise ValueError("alternative plans require indexes; incorporate unconditional plans in baseline")
                required = self.closure(required)
                cost = _number(plan["cost"], f"{identifier}.{plan_id}.cost", nonnegative=True)
                plans.append((cost, plan_id, required))
            plans.sort(key=lambda item: (item[0], item[1]))
            # All plans remain in the input/evidence. An earlier plan costs
            # no more (and wins the stable-ID tie), so a subset of the closed
            # requirements dominates this plan for every deployment. Keep
            # earlier equal-cost supersets: removing those would change the
            # stable chosen-plan ID even though the objective is unchanged.
            # This also removes repeated-use plans with identical closures.
            undominated = []
            for plan in plans:
                if not any(required & plan[2] == required
                           for _, _, required in undominated):
                    undominated.append(plan)
            plans = undominated
            self.queries.append((identifier, frequency, baseline, plans))
            # The objective-only bit positions retain the exact (cost, ID)
            # order within each query. A missing candidate excludes every plan
            # that requires it, including transitive prerequisites. The lowest
            # surviving bit is therefore the original first enabled plan.
            # Details still retain all plans, including zero-frequency queries.
            if self.mode == "plans" and frequency:
                first = len(self._objective_gains)
                for cost, _, required in plans:
                    if cost >= baseline:
                        break
                    bit = 1 << len(self._objective_gains)
                    self._objective_gains.append(frequency * (baseline - cost))
                    for i in _bits(required):
                        self._plans_requiring[i] |= bit
                count = len(self._objective_gains) - first
                if count:
                    self._objective_query_masks.append(((1 << count) - 1) << first)
            # On-demand pricing leaves a plan unpriced only when its closed
            # requirements cannot be deployed at the demand budget. Every
            # search below skips such a plan without reading its cost, so the
            # model is exact for this budget. A larger budget must price it.
            for plan in query.get("unpriced_plans", []):
                plan_id = plan.get("id")
                if not isinstance(plan_id, str) or not plan_id or plan_id in plan_ids:
                    raise ValueError(f"{identifier}: plan IDs must be nonempty and unique")
                plan_ids.add(plan_id)
                if "cost" in plan:
                    raise ValueError(f"{identifier}.{plan_id}: an unpriced plan must not carry a cost")
                required = self.closure(self.mask(plan.get("requires", [])))
                if not required or not self.violations(required):
                    raise ValueError(f"{identifier}.{plan_id}: unpriced plan is deployable at "
                                     f"budget {data['budget_bytes']}; price it on demand first")
        self.has_dependencies = any(self.prerequisites)
        self._prepare_objective()

    # The objective is evaluated up to the heuristic budget (100k times), so
    # it uses an exact integer form of the same rationals. Every gain and
    # cost is scaled by the least common multiple of their denominators; the
    # sum divided by it is the same Fraction as summing the Fractions. Per
    # byte of the candidate mask, tables hold the union of the plans that the
    # absent candidates disable and the sum of the present candidates' costs.
    _CHUNK = 8

    def _byte_tables(self, values, combine, empty):
        """Per byte of a candidate mask, combine(values) over its set bits."""
        tables = []
        for chunk in range(self._mask_bytes):
            table = [empty] * 256
            for byte in range(1, 256):
                low = byte & -byte
                i = chunk * self._CHUNK + low.bit_length() - 1
                table[byte] = combine(table[byte ^ low], values[i] if i < self.n else empty)
            tables.append(table)
        return tables

    def _bytes(self, mask):
        return mask.to_bytes(self._mask_bytes, "little")

    def _prepare_feasibility(self):
        """Exact integer tables for the size, resources, closure and conflicts
        of a mask; the feasibility search asks these for every bundle."""
        self._mask_bytes = (self.n + self._CHUNK - 1) // self._CHUNK
        self._size_scale = math.lcm(*(size.denominator for size in self.sizes)) if self.sizes else 1
        self._size_tables = self._byte_tables([int(size * self._size_scale) for size in self.sizes],
                                              int.__add__, 0)
        self._budget_source, self._budget_scaled = self.budget, self.budget * self._size_scale
        self._resource_tables = {name: self._byte_tables(values, int.__add__, 0)
                                 for name, values in self.resources.items()}
        self._closure_tables = self._byte_tables(self.closures, int.__or__, 0)
        self._conflict_tables = self._byte_tables(self.conflicts, int.__or__, 0)

    def _prepare_objective(self):
        values = self._objective_gains + self.costs
        self._scale = math.lcm(*(value.denominator for value in values)) if values else 1
        gains = [int(value * self._scale) for value in self._objective_gains]
        costs = [int(value * self._scale) for value in self.costs]
        self._objective_gain_ints = gains
        self._excluded_tables = self._byte_tables(self._plans_requiring, int.__or__, 0)
        self._cost_tables = self._byte_tables(costs, int.__add__, 0)

    @staticmethod
    def _unknown(identifier):
        raise ValueError(f"unknown candidate: {identifier}")

    def mask(self, identifiers):
        if not isinstance(identifiers, (list, tuple, set)):
            raise ValueError("candidate references must be a list")
        result = 0
        for identifier in identifiers:
            if identifier not in self.positions:
                self._unknown(identifier)
            result |= 1 << self.positions[identifier]
        return result

    def _lookup(self, tables, data, combine, empty):
        result = empty
        for table, byte in zip(tables, data):
            if byte:
                result = combine(result, table[byte])
        return result

    def closure(self, mask):
        return self._lookup(self._closure_tables, self._bytes(mask), int.__or__, 0)

    def _size_scaled(self, data):
        return self._lookup(self._size_tables, data, int.__add__, 0)

    def size(self, mask):
        return Fraction(self._size_scaled(self._bytes(mask)), self._size_scale)

    def resource_usage(self, mask):
        data = self._bytes(mask)
        return {name: self._lookup(tables, data, int.__add__, 0)
                for name, tables in self._resource_tables.items()}

    def violations(self, mask):
        errors = []
        data = self._bytes(mask)
        # The budget is a public attribute that callers may replace after
        # construction; rescale whenever it is another value.
        if self._budget_source is not self.budget:
            self._budget_source, self._budget_scaled = self.budget, self.budget * self._size_scale
        if self._size_scaled(data) > self._budget_scaled:
            errors.append("storage budget exceeded")
        for name, tables in self._resource_tables.items():
            if self._lookup(tables, data, int.__add__, 0) > self.resource_limits[name]:
                errors.append("resource limit exceeded: " + name)
        if self._lookup(self._closure_tables, data, int.__or__, 0) != mask:
            errors.append("missing prerequisites")
        # Conflicts are symmetric: a selected candidate conflicts with another
        # selected one exactly when the union of their conflicts meets the mask.
        if self._lookup(self._conflict_tables, data, int.__or__, 0) & mask:
            errors.append("conflicting candidates selected")
        return errors

    def objective(self, mask):
        if self.mode == "independent":
            return sum((self.gains[i] for i in _bits(mask)), Fraction())
        mask &= self.all
        excluded, total = 0, 0
        present = mask.to_bytes(self._mask_bytes, "little")
        absent = (self.all & ~mask).to_bytes(self._mask_bytes, "little")
        for excluded_table, cost_table, here, missing in zip(
                self._excluded_tables, self._cost_tables, present, absent):
            excluded |= excluded_table[missing]
            total -= cost_table[here]
        enabled = ~excluded
        gains = self._objective_gain_ints
        for query_mask in self._objective_query_masks:
            available = query_mask & enabled
            if available:
                total += gains[(available & -available).bit_length() - 1]
        return Fraction(total, self._scale)

    def details(self, mask):
        value = self.objective(mask)
        query_plans = []
        gross = Fraction()
        for identifier, frequency, baseline, plans in self.queries:
            cost, chosen = baseline, None
            for alternative, plan_id, required in plans:
                if alternative >= cost:
                    break
                if required & mask == required:
                    cost, chosen = alternative, plan_id
                    break
            gross += frequency * (baseline - cost)
            query_plans.append({"query": identifier, "plan": chosen,
                                "frequency": _text(frequency), "cost": _text(cost),
                                "baseline_cost": _text(baseline),
                                "weighted_saving": _text(frequency * (baseline - cost))})
        errors = self.violations(mask)
        return {**copy.deepcopy(self.metadata),
                "plan_universe": copy.deepcopy(self.plan_universe),
                "plan_generation": copy.deepcopy(self.plan_generation),
                "selected": [self.ids[i] for i in _bits(mask)],
                "build_order": [self.ids[i] for i in self.build_order if mask & (1 << i)],
                "feasible": not errors, "violations": errors,
                "size_bytes": _text(self.size(mask)), "budget_bytes": _text(self.budget),
                "resource_usage": self.resource_usage(mask),
                "resource_limits": dict(self.resource_limits),
                "objective": _text(value), "query_plans": query_plans,
                "cost_breakdown": {
                    "gross_query_saving": _text(gross) if self.mode == "plans" else None,
                    "maintenance_cost": _text(sum((self.maintenance[i] for i in _bits(mask)), Fraction())) if self.mode == "plans" else None,
                    "build_cost": _text(sum((self.build[i] for i in _bits(mask)), Fraction())) if self.mode == "plans" else None,
                    "independent_net_gain": _text(value) if self.mode == "independent" else None}}


def _evaluate(problem, selected):
    """Evaluate one selection; feasibility errors are explicit, never repaired."""
    model = problem if isinstance(problem, _Problem) else _Problem(problem)
    return model.details(model.mask(selected))


def _result(model, mask, upper, algorithm, certificate, statistics):
    lower = model.objective(mask)
    if model.violations(mask) or upper < lower or lower < 0:
        raise AssertionError("invalid selection certificate")
    result = model.details(mask)
    optimal = lower == upper
    ratio = lower / upper if upper else Fraction(1)
    certificate["plan_universe_scope"] = model.plan_universe["scope"]
    result.update({"mode": model.mode, "algorithm": algorithm,
                   "upper_bound": _text(upper), "absolute_gap": _text(upper - lower),
                   "relative_gap_to_upper_bound": _text(1 - ratio),
                   "optimal": optimal,
                   "optimal_for_supplied_plans": optimal,
                   "global_rewrite_optimality": "not_established",
                   "global_rewrite_upper_bound": None,
                   "bound_scope": model.plan_universe["scope"],
                   "plan_universe": copy.deepcopy(model.plan_universe),
                   "plan_generation": copy.deepcopy(model.plan_generation),
                   "guarantee": {"certified_ratio": _text(ratio),
                                 "positive_ratio_certified": ratio > 0,
                                 "scope": _SCOPE + "; bounds and structural ratios apply only to " + model.plan_universe["scope"] +
                                          "; generator completeness is scoped metadata, not proof of every legal multi-view rewrite",
                                 "plan_universe_scope": model.plan_universe["scope"],
                                 "uniform_constant_for_general_inputs": False},
                   "certificate": certificate, "statistics": statistics})
    return result


def _general(model, max_nodes, max_heuristic_evaluations, *, initial_incumbents=()):
    def forbid(mask):
        out = 0
        for i in _bits(mask):
            out |= model.dependents[i]
        return out
    impossible = 0
    for i, closure in enumerate(model.closures):
        if model.violations(closure):
            impossible |= 1 << i
    impossible = forbid(impossible)
    def upper(selected, excluded):
        if model.mode == "independent":
            return model.objective(selected) + sum((max(Fraction(), model.gains[i])
                for i in _bits(model.all & ~(selected | excluded))), Fraction())
        value = -sum((model.costs[i] for i in _bits(selected)), Fraction())
        # Each eventual query plan must fit alongside the views already
        # included at this node. Cache by closed bundle: parameter instances
        # often share exactly the same physical requirements.
        possible = {}
        for _, frequency, baseline, plans in model.queries:
            cost = baseline
            for alternative, _, required in plans:
                if alternative >= cost:
                    break
                if required & excluded:
                    continue
                if required not in possible:
                    possible[required] = not model.violations(selected | required)
                if possible[required]:
                    cost = alternative
                    break
            value += frequency * (baseline - cost)
        return value
    bundles = set(model.closures)
    for _, _, _, plans in model.queries:
        bundles.update(required for _, _, required in plans)
    # A complete feasibility pass is separate from the capped objective
    # evaluations. An infeasible plan closure cannot be part of any feasible
    # solution, even if all its individual prerequisites would fit separately.
    bundles = sorted(bundle for bundle in bundles
                     if not bundle & impossible and not model.violations(bundle))
    feasible_bundles = set(bundles)
    required_plan_bundles = {required for _, _, _, plans in model.queries
                             for _, _, required in plans if required in feasible_bundles}
    zero_penalties = model.mode == "plans" and not any(model.costs)
    positive_queries = 0
    feasible_query_savings = []
    feasible_plan_upper = Fraction()
    if zero_penalties:
        for identifier, frequency, baseline, plans in model.queries:
            saving = max([Fraction()] + [frequency * (baseline - cost)
                          for cost, _, required in plans if required in feasible_bundles])
            feasible_plan_upper += saving
            positive_queries += saving > 0
            feasible_query_savings.append({"query": identifier, "maximum_weighted_saving": _text(saving)})
    root_upper = max(Fraction(), upper(0, impossible))
    if zero_penalties:
        root_upper = min(root_upper, feasible_plan_upper)
    best, best_value, evaluations = 0, Fraction(), 0
    first_round_evaluated = set()
    first_round_best_bundle, first_round_best_value = 0, Fraction()
    # Bundle improvements recognize complementarity inside each complete plan.
    # A full first round certifies 1/Q when all candidate penalties are zero:
    # every optimal query plan's closure is feasible on its own, and the best
    # such bundle saves at least one Qth of the sum across positive queries.
    # Positive shared prerequisite costs invalidate that argument.
    values = {0: Fraction()}
    cache_hits = 0
    first_round_order = bundles
    priority_lower_bounds = {}
    priority_plan_scans = 0
    budgeted_priority = model.mode == "plans" and 0 < max_heuristic_evaluations < len(bundles)
    if budgeted_priority:
        # A short objective budget must not be spent on ID-ordered singleton
        # closures that do not enable any complete query plan. Score only
        # supplied complete requirements, without invoking the cost oracle:
        # max saving per (query, closed requirements), then sum over queries.
        # Enabling extra plans can only increase gross savings, so subtracting
        # the exact closed deployment penalties gives a valid objective lower
        # bound. This is a priority, never a substitute for evaluation.
        priority_lower_bounds = {bundle: -sum((model.costs[i] for i in _bits(bundle)), Fraction())
                                 for bundle in required_plan_bundles}
        for _, frequency, baseline, plans in model.queries:
            per_bundle = {}
            for cost, _, required in plans:
                priority_plan_scans += 1
                if required in required_plan_bundles:
                    benefit = frequency * max(Fraction(), baseline - cost)
                    per_bundle[required] = max(per_bundle.get(required, Fraction()), benefit)
            for bundle, benefit in per_bundle.items():
                priority_lower_bounds[bundle] += benefit
        sizes = {bundle: model.size(bundle) for bundle in required_plan_bundles}
        absolute = sorted(required_plan_bundles,
                          key=lambda mask: (-priority_lower_bounds[mask], sizes[mask], mask))
        density = sorted(required_plan_bundles,
                         key=lambda mask: (-priority_lower_bounds[mask] / sizes[mask],
                                           -priority_lower_bounds[mask], sizes[mask], mask))
        first_round_order, scheduled = [], set()
        for pair in zip(absolute, density):
            for bundle in pair:
                if bundle not in scheduled:
                    first_round_order.append(bundle)
                    scheduled.add(bundle)
        first_round_order.extend(bundle for bundle in bundles if bundle not in scheduled)
    first_round_priority_evidence = []
    for bundle in first_round_order:
        if evaluations >= max_heuristic_evaluations:
            break
        value = model.objective(bundle)
        values[bundle] = value
        evaluations += 1
        first_round_evaluated.add(bundle)
        if budgeted_priority:
            first_round_priority_evidence.append({"selected": [model.ids[i] for i in _bits(bundle)],
                "complete_plan_gain_lower_bound": (_text(priority_lower_bounds[bundle])
                                                   if bundle in priority_lower_bounds else None),
                "evaluated_objective": _text(value)})
        if bundle in required_plan_bundles and (value, -bundle) > (
                first_round_best_value, -first_round_best_bundle):
            first_round_best_bundle, first_round_best_value = bundle, value
        if (value, -bundle) > (best_value, -best):
            best, best_value = bundle, value

    # Retain both absolute-gain and marginal-gain-per-new-byte trajectories.
    # The former can spend the entire budget on one large view; the latter
    # can miss a valuable large bundle. Keeping their best feasible result
    # avoids relying on either heuristic as an approximation theorem.
    positive_seeds = [mask for mask, value in values.items() if value > 0]
    density_seed = max(positive_seeds, key=lambda mask: (
        values[mask] / model.size(mask), values[mask], -mask), default=0)
    bundle_seed = best
    incumbent_evidence = []
    incumbent_evaluations = 0
    for name, mask in initial_incumbents:
        if model.violations(mask):
            raise ValueError('Initial selection incumbent must be feasible: ' + name)
        if mask not in values:
            values[mask] = model.objective(mask)
            incumbent_evaluations += 1
        value = values[mask]
        incumbent_evidence.append({'method': name, 'selected': [model.ids[i] for i in _bits(mask)],
            'objective': _text(value), 'size_bytes': _text(model.size(mask))})
        # Reference policies are complete feasible decisions under precisely
        # this objective. They remain incumbents even if the optional search
        # budget is zero, or if a later augmentation cannot improve on them.
        if (value, -model.size(mask), -mask) > (best_value, -model.size(best), -best):
            best, best_value = mask, value

    # Ranked references can fill the budget with several interchangeable
    # views. Release their exactly redundant storage before augmentation,
    # while retaining the original feasible objective as an incumbent floor.
    # Every uncached pruning evaluation uses the same bounded search allowance.
    incumbent_pruning = []
    incumbent_pruning_evaluations = 0

    def incumbent_pruning_value(mask):
        nonlocal evaluations, incumbent_pruning_evaluations, cache_hits
        if mask in values:
            cache_hits += 1
            return values[mask]
        if evaluations >= max_heuristic_evaluations:
            return None
        values[mask] = model.objective(mask)
        evaluations += 1
        incumbent_pruning_evaluations += 1
        return values[mask]

    compact_incumbents = []
    for name, mask in initial_incumbents:
        compact, evidence = _prune_redundant(model, mask,
            evaluate_mask=incumbent_pruning_value, objective=values[mask])
        incumbent_pruning.append({'method': name, **evidence})
        compact_incumbents.append((name, compact))
        if (values[compact], -model.size(compact), -compact) > (
                best_value, -model.size(best), -best):
            best, best_value = compact, values[compact]

    def augment(seeds):
        nonlocal best, best_value, evaluations, cache_hits
        trajectories = {name: mask for name, mask, _ in seeds}
        density_policies = {name for name, _, density in seeds if density}
        active = set(trajectories)
        while active and evaluations < max_heuristic_evaluations:
            for policy in trajectories:
                if policy not in active or evaluations >= max_heuristic_evaluations:
                    continue
                current = trajectories[policy]
                current_value = values[current]
                candidate = current
                score = (Fraction(), Fraction(), -current)
                for bundle in bundles:
                    proposed = current | bundle
                    if proposed == current or model.violations(proposed):
                        continue
                    if proposed in values:
                        value = values[proposed]
                        cache_hits += 1
                    else:
                        if evaluations >= max_heuristic_evaluations:
                            break
                        value = model.objective(proposed)
                        values[proposed] = value
                        evaluations += 1
                    gain = value - current_value
                    if gain <= 0:
                        continue
                    priority = gain / model.size(proposed & ~current) if policy in density_policies else gain
                    proposed_score = (priority, value, -proposed)
                    if proposed_score > score:
                        score = proposed_score
                        candidate = proposed
                    # A partially scanned round still supplies valid incumbents.
                    if (value, -proposed) > (best_value, -best):
                        best, best_value = proposed, value
                if candidate == current:
                    active.remove(policy)
                else:
                    trajectories[policy] = candidate
        return trajectories

    seeds = [("absolute_gain", bundle_seed, False),
             ("marginal_gain_per_byte", density_seed, True)]
    for name, mask in compact_incumbents:
        seeds.extend([(name + '_absolute_gain', mask, False),
                      (name + '_marginal_gain_per_byte', mask, True)])
    trajectories = augment(seeds)

    # Neither greedy trajectory can evict an early budget-consuming view.
    # Start independent searches from unions of complete plan closures. This
    # also permits negative intermediate seeds when costs are shared: the
    # global incumbent stays nonnegative, but an improving augmentation can
    # cross a negative partial deployment on its way to a profitable union.
    # The first two trajectories keep their original evaluation allowance;
    # split only the remainder between pair discovery and pair augmentation.
    # Infeasible/cache-hit pairs count against a separate explicit check cap.
    pair_checks = pair_feasible = pair_evaluations = 0
    pair_check_limit = max_heuristic_evaluations
    pair_total = len(required_plan_bundles) * (len(required_plan_bundles) - 1) // 2
    pair_absolute = pair_density = None
    pair_evaluation_limit = evaluations + (max_heuristic_evaluations - evaluations + 1) // 2
    if evaluations < max_heuristic_evaluations and best_value < root_upper:
        pair_order = sorted(required_plan_bundles,
                            key=lambda mask: (-values[mask], model.size(mask), mask))
        stop_pairs = False
        # Prefix-balanced order visits every pair among the top k bundles
        # before introducing rank k+1. It avoids spending the entire budget
        # pairing just the first (possibly large) bundle with all others.
        for right in range(1, len(pair_order)):
            for left in range(right):
                if pair_checks >= pair_check_limit or evaluations >= pair_evaluation_limit:
                    stop_pairs = True
                    break
                pair_checks += 1
                proposed = pair_order[left] | pair_order[right]
                if model.violations(proposed):
                    continue
                pair_feasible += 1
                if proposed in values:
                    value = values[proposed]
                    cache_hits += 1
                else:
                    value = model.objective(proposed)
                    values[proposed] = value
                    evaluations += 1
                    pair_evaluations += 1
                if pair_absolute is None or (value, -proposed) > (values[pair_absolute], -pair_absolute):
                    pair_absolute = proposed
                if pair_density is None or (value / model.size(proposed), value, -proposed) > (
                        values[pair_density] / model.size(pair_density), values[pair_density], -pair_density):
                    pair_density = proposed
                if (value, -proposed) > (best_value, -best):
                    best, best_value = proposed, value
            if stop_pairs:
                break
        if pair_absolute is not None:
            trajectories.update(augment([("paired_absolute_gain", pair_absolute, False),
                                         ("paired_marginal_gain_per_byte", pair_density, True)]))
    # A budget-blocked incumbent can improve by removing one or two candidates
    # (and their dependents), then adding one complete plan closure. Use only the
    # remaining objective allowance; cap both rounds and feasibility checks.
    # Keeping the incumbent preserves all first-round/pair certificates.
    exchange_checks = exchange_evaluations = exchange_rounds = 0
    exchange_check_limit = 2 * max_heuristic_evaluations

    def exchange_value(mask):
        nonlocal evaluations, exchange_evaluations, cache_hits
        if mask in values:
            cache_hits += 1
            return values[mask]
        if evaluations >= max_heuristic_evaluations:
            return None
        value = model.objective(mask)
        values[mask] = value
        evaluations += 1
        exchange_evaluations += 1
        return value

    for _ in range(model.n):
        if (evaluations >= max_heuristic_evaluations or
                exchange_checks >= exchange_check_limit or best_value >= root_upper):
            break
        incumbent, incumbent_value = best, best_value
        proposed_best, proposed_value = incumbent, incumbent_value
        members = list(_bits(incumbent))
        for removed_count in (1, 2):
            if removed_count == 1:
                remainders = [incumbent & ~model.dependents[i] for i in members]
            else:
                pairs = {incumbent & ~(model.dependents[i] | model.dependents[j])
                         for pos,i in enumerate(members) for j in members[pos+1:]}
                ranked = []
                for remainder in sorted(pairs):
                    if exchange_checks >= exchange_check_limit:break
                    value = exchange_value(remainder)
                    if value is None:break
                    freed = model.size(incumbent & ~remainder)
                    ranked.append(((incumbent_value-value)/freed, -value, remainder))
                remainders = [row[2] for row in sorted(ranked)]
            for remainder in remainders:
                for bundle in bundles:
                    if (evaluations >= max_heuristic_evaluations or
                            exchange_checks >= exchange_check_limit):
                        break
                    exchange_checks += 1
                    proposed = remainder | bundle
                    if proposed == incumbent or model.violations(proposed):
                        continue
                    value = exchange_value(proposed)
                    if value > incumbent_value and (value, -proposed) > (proposed_value, -proposed_best):
                        proposed_best, proposed_value = proposed, value
            if proposed_value > incumbent_value:
                break
        if proposed_value <= incumbent_value:
            break
        best, best_value = proposed_best, proposed_value
        exchange_rounds += 1
        trajectories.update(augment([('exchange_refill_absolute', best, False),
                                     ('exchange_refill_density', best, True)]))
    if exchange_rounds:
        trajectories['bounded_two_removal_plan_bundle_exchange'] = best
    # Prioritize high modeled exposure, purely as a search order. The upper
    # bound and partition into include/exclude children provide the certificate.
    exposure = [max(Fraction(), gain) for gain in model.gains]
    if model.mode == "plans":
        exposure = [Fraction() for _ in model.ids]
        for _, frequency, baseline, plans in model.queries:
            for cost, _, required in plans:
                saving = frequency * max(Fraction(), baseline - cost)
                for i in _bits(required):
                    exposure[i] += saving
    order = sorted(range(model.n), key=lambda i: (-exposure[i] / model.sizes[i], model.ids[i]))
    queue = []
    sequence = 0
    if root_upper > best_value:
        heapq.heappush(queue, (-root_upper, sequence, 0, impossible))
    nodes = 0
    while queue and nodes < max_nodes:
        neg_bound, _, selected, excluded = heapq.heappop(queue)
        if -neg_bound <= best_value:
            continue
        nodes += 1
        undecided = model.all & ~(selected | excluded)
        if not undecided:
            value = model.objective(selected)
            if value > best_value:
                best, best_value = selected, value
            continue
        branch = next(i for i in order if undecided & (1 << i))
        included = selected | model.closures[branch]
        children = [(selected, excluded | model.dependents[branch])]
        if not (included & excluded) and not model.violations(included):
            conflicts = 0
            for i in _bits(included):
                conflicts |= model.conflicts[i]
            new_excluded = excluded | forbid(conflicts)
            if not included & new_excluded:
                children.append((included, new_excluded))
        for child_selected, child_excluded in children:
            value = model.objective(child_selected)
            if value > best_value:
                best, best_value = child_selected, value
            bound = min(root_upper, upper(child_selected, child_excluded))
            if bound > best_value:
                sequence += 1
                heapq.heappush(queue, (-bound, sequence, child_selected, child_excluded))
    # Stale frontier entries below an improved incumbent no longer represent
    # unresolved opportunity. A node cap alone never confers optimal status.
    while queue and -queue[0][0] <= best_value:
        heapq.heappop(queue)
    frontier_upper = max(best_value, -queue[0][0] if queue else best_value)
    complete_bundle_pass = required_plan_bundles.issubset(first_round_evaluated)
    complete_pair_pass = pair_checks == pair_total
    seed_width = 2 if complete_pair_pass else 1
    beta = (Fraction(min(seed_width, positive_queries), positive_queries) if positive_queries else Fraction(1)) if (
        zero_penalties and (complete_bundle_pass or positive_queries == 0)) else None
    structural_upper = best_value / beta if beta is not None else None
    certified_upper = min(frontier_upper, structural_upper) if structural_upper is not None else frontier_upper
    result = _result(model, best, certified_upper, "bundle_branch_and_bound", {
        "structural_ratio": _text(beta) if beta is not None else None,
        "structural_ratio_reason": ("no_feasible_positive_query_plan" if positive_queries == 0 else
                                    "complete_feasible_plan_pair_pass_with_zero_candidate_costs" if complete_pair_pass and positive_queries > 1 else
                                    "complete_feasible_plan_closure_pass_with_zero_candidate_costs") if beta is not None else None,
        "positive_query_count": positive_queries if zero_penalties else None,
        "positive_query_count_scope": "Input query items with positive frequency and at least one positive-saving feasible complete-plan closure; parameter variants count separately",
        "zero_candidate_costs": zero_penalties,
        "bundle_coverage": {"required_plan_closures": len(required_plan_bundles),
                            "evaluated_first_round": len(required_plan_bundles & first_round_evaluated),
                            "complete": complete_bundle_pass},
        "initial_bundle_priority": {
            "policy": ("interleaved_complete_plan_gain_lower_bound_and_density"
                       if budgeted_priority else "stable_mask_order"),
            "lower_bound_scope": "Per-query maximum saving for identical closed plan requirements, summed across queries, minus exact selected-view penalties",
            "scored_complete_plan_bundles": len(priority_lower_bounds),
            "evaluated_prefix": first_round_priority_evidence},
        "pair_coverage": {"total_distinct_closure_pairs": pair_total,
                          "checked_pairs": pair_checks, "feasible_pairs": pair_feasible,
                          "complete": complete_pair_pass,
                          "scope": "All unions of two distinct feasible closed plan requirements; feasible unions must have evaluated objectives"},
        "first_round_best_plan_bundle": [model.ids[i] for i in _bits(first_round_best_bundle)],
        "first_round_best_plan_bundle_objective": _text(first_round_best_value),
        "initial_feasible_incumbents": incumbent_evidence,
        "initial_incumbent_pruning": incumbent_pruning,
        "initial_incumbent_objective_floor": _text(max([Fraction()] + [values[mask] for _, mask in initial_incumbents])),
        "initial_incumbent_policy": "retain every complete feasible reference decision; improve only with the same exact modeled objective",
        "heuristic_trajectories": {policy: {
            "selected": [model.ids[i] for i in _bits(mask)],
            "objective": _text(values[mask])} for policy, mask in trajectories.items()},
        "feasible_query_savings": feasible_query_savings if zero_penalties else None,
        "feasible_plan_upper_bound": _text(feasible_plan_upper) if zero_penalties else None,
        "structural_upper_bound": _text(structural_upper) if structural_upper is not None else None,
        "root_upper_bound": _text(root_upper),
        "frontier_upper_bound": _text(frontier_upper),
        "unresolved_nodes": len(queue),
        "search_complete": not queue,
        "assumptions": (["complete costed alternatives per query",
                         "nonnegative additive maintenance/build costs"]
                        if model.mode == "plans" else
                        ["independent additive net gains, including prerequisite costs"]) +
                       ["acyclic prerequisite dependencies"],
        "upper_bound_relaxation": (
            "best not-excluded plan per query whose closed requirements fit with the included views; ignore competition among queries and subtract already selected costs"
            if model.mode == "plans" else
            "selected net gains plus every undecided positive net gain; ignore remaining budget, conflicts and prerequisite costs"),
        "no_uniform_ratio_reason": ("min(k,Q)/Q for k=1 or 2 depends on the number of positive queries, which can grow with the input"
                                    if beta is not None else "No complete zero-penalty plan-bundle certificate; general costs need not be monotone or submodular")},
        {"expanded_nodes": nodes, "max_nodes": max_nodes,
         "heuristic_evaluations": evaluations,
         "initial_incumbent_objective_evaluations": incumbent_evaluations,
         "initial_incumbent_pruning_objective_evaluations": incumbent_pruning_evaluations,
         "heuristic_objective_cache_hits": cache_hits,
         "heuristic_priority_plan_scans": priority_plan_scans,
         "heuristic_pair_checks": pair_checks,
         "max_heuristic_pair_checks": pair_check_limit,
         "heuristic_pair_objective_evaluations": pair_evaluations,
         "heuristic_exchange_checks": exchange_checks,
         "heuristic_exchange_objective_evaluations": exchange_evaluations,
         "heuristic_exchange_improving_rounds": exchange_rounds,
         "max_heuristic_exchange_checks": exchange_check_limit,
         "feasible_bundles": len(bundles),
         "max_heuristic_evaluations": max_heuristic_evaluations})
    if beta is not None:
        result["guarantee"]["structural_ratio"] = _text(beta)
    return result



def optimize_lean(problem, *, max_heuristic_evaluations=1000):
    """Greedy-1k with one-shot pruning instead of repeated trial deletions.

    The search is optimize()'s own: the frequency and density reference
    incumbents, the bundle rounds, augmentation, pair seeds and exchanges, all
    within `max_heuristic_evaluations`. optimize() then prunes redundant views
    by repeatedly deleting dependent-closed storage and re-evaluating, which
    dominates its run time on large pools without changing the objective.
    Here the selection keeps exactly the dependency closures of the plans its
    queries use: an unused view cannot change any query's chosen plan, so the
    objective is unchanged by construction (and re-checked).
    """
    require_rewrite_model(problem)
    _integer(max_heuristic_evaluations, "max_heuristic_evaluations")
    from .ranked_baselines import _reference_incumbents
    model = _Problem(problem)
    references = _reference_incumbents(problem, model)
    incumbents = [(method, mask) for method, mask, _ in references]
    result = _general(model, 0, max_heuristic_evaluations, initial_incumbents=incumbents)
    searched = model.mask(result['selected'])
    value = model.objective(searched)
    keep = 0
    for _, frequency, baseline, plans in model.queries:
        for cost, _, required in plans:
            if cost >= baseline:
                break
            if required & searched == required:
                keep |= required
                break
    if model.objective(keep) != value or model.violations(keep):
        keep = searched
    result.update(model.details(keep))
    if Fraction(result['objective']) != value:
        raise AssertionError('Usage pruning changed the searched objective')
    floor = max([Fraction()] + [model.objective(mask) for _, mask in incumbents])
    if value < floor:
        raise AssertionError('Approximate selection lost a feasible baseline incumbent')
    result['certificate']['redundancy_pruning'] = {
        'policy': 'keep the dependency closures of the chosen plans; objective rechecked',
        'pruned_candidates': [model.ids[i] for i in _bits(searched & ~keep)]}
    result['statistics']['ranked_reference_selection_seconds'] = {
        method: seconds for method, _, seconds in references}
    result['guarantee']['not_worse_than_ranked_baselines_in_same_model'] = True
    result["algorithm"] = "view_bundle_greedy_one_shot_pruning"
    result["selection_model"] = "query_rewrite_cost"
    return result

def require_rewrite_model(problem):
    mode = problem.mode if isinstance(problem, _Problem) else problem.get("mode", "plans")
    if mode != "plans":
        raise ValueError("selection/ supports only the query-rewrite cost model (mode=plans)")


def evaluate(problem, selected):
    require_rewrite_model(problem)
    return _evaluate(problem, selected)


def _prune_redundant(model, mask, *, evaluate_mask=None, objective=None):
    """Free storage without changing the exact full-model objective.

    Removing a prerequisite also removes its selected transitive dependents.
    Try the largest resulting byte saving first, then the stable candidate ID,
    and restart after an accepted deletion. Every accepted set remains feasible
    and has exactly the original rational objective. This is a deterministic
    deletion fixed point, not a globally minimum-storage tie-break certificate.
    A supplied evaluator may return None when its search allowance is exhausted;
    accepted deletions remain exact but no deletion fixed point is then claimed.
    """
    if model.violations(mask):
        raise ValueError('Redundancy pruning requires a feasible deployment')
    original = mask
    if objective is None:
        objective = model.objective(mask)
    if evaluate_mask is None:
        evaluate_mask = model.objective
    steps, evaluations = [], 0
    stopped = False
    while mask:
        options = [(model.size(mask & model.dependents[i]), model.ids[i],
                    mask & ~model.dependents[i]) for i in _bits(mask)]
        changed = False
        seen = set()
        for freed, identifier, proposed in sorted(options, key=lambda row: (-row[0], row[1])):
            if proposed in seen:
                continue
            seen.add(proposed)
            if model.violations(proposed):
                raise AssertionError('Dependent-closed deletion broke feasibility')
            value = evaluate_mask(proposed)
            if value is None:
                stopped = True
                break
            evaluations += 1
            if value != objective:
                continue
            steps.append({'root_candidate': identifier,
                'removed': [model.ids[i] for i in _bits(mask & ~proposed)],
                'freed_bytes': _text(freed), 'preserved_objective': _text(objective)})
            mask, changed = proposed, True
            break
        if stopped or not changed:
            break
    return mask, {'policy': 'largest_dependent_closed_storage_deletion_then_candidate_id',
        'objective_preserved_exactly': True, 'preserved_objective': _text(objective),
        'initial_selected': [model.ids[i] for i in _bits(original)],
        'removed_candidates': [model.ids[i] for i in _bits(original & ~mask)],
        'freed_bytes': _text(model.size(original) - model.size(mask)),
        'objective_evaluations': evaluations, 'steps': steps,
        'dependent_closed_deletion_fixed_point': not stopped,
        'evaluation_allowance_exhausted': stopped, 'globally_minimum_storage_proven': False}


def optimize(problem, *, max_heuristic_evaluations=100000):
    """Bundle improvement with feasible reference incumbents and exact pruning.

    Frequency and singleton density are inexpensive initial decisions only.
    The returned exact modeled objective is at least each baseline's objective,
    including when the optional bundle-search budget is zero. This does not
    promise a strict gap or a corresponding ordering of actual query latency.
    """
    require_rewrite_model(problem)
    _integer(max_heuristic_evaluations, "max_heuristic_evaluations")
    # Local import avoids the ranked-baseline module's evaluator dependency
    # creating an import cycle. Baseline definitions themselves are unchanged.
    from .ranked_baselines import _reference_incumbents
    model = _Problem(problem)
    references = _reference_incumbents(problem, model)
    incumbents = [(method, mask) for method, mask, _ in references]
    result = _general(model, 0, max_heuristic_evaluations, initial_incumbents=incumbents)
    selected, pruning = _prune_redundant(model, model.mask(result['selected']))
    result.update(model.details(selected))
    result['certificate']['redundancy_pruning'] = pruning
    result['statistics']['redundancy_objective_evaluations'] = pruning['objective_evaluations']
    result['statistics']['ranked_reference_selection_seconds'] = {
        method: seconds for method, _, seconds in references}
    floor = max([Fraction()] + [model.objective(mask) for _, mask, _ in references])
    if Fraction(result['objective']) < floor:
        raise AssertionError('Approximate selection lost a feasible baseline incumbent')
    result['guarantee']['not_worse_than_ranked_baselines_in_same_model'] = True
    result["algorithm"] = "view_bundle_greedy"
    result["selection_model"] = "query_rewrite_cost"
    return result
