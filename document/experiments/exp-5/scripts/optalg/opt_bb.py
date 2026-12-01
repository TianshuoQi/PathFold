"""Exact index selection without a solver: decomposition + knapsack DP + branch and bound.

Problem (after the exact plan-choice reduction of selection.exact): every query
picks at most one of its positive-gain plans; the deployed set is the union of
the chosen plans' (dependency-closed) requirements; storage <= budget and every
resource <= its limit. Maximize the total gain; among optimal selections take
the smallest storage.

Exactness:
* Queries that share no candidate (directly or through other queries) form
  independent components, coupled only by the storage budget and the resource
  limits.
* Resource limits are dropped only when provably slack, or relaxed and then
  checked on the result (a relaxed optimum that satisfies them is optimal).
* Small components are enumerated completely and merged by an exact multiple
  choice knapsack DP over storage units (sizes share a common unit).
* The large components are searched by depth-first branch and bound over the
  plan choices of their queries. A node is cut only when an upper bound on
  every completion is strictly below the incumbent value: the bound is a
  Lagrangian relaxation of the storage budget with each index's price split
  among the free queries that may still use it, valid for every multiplier
  >= 0 and every split. Floats appear only in the bound, which is compared
  with a relative margin of 1e-9 (its rounding error is below 1e-13 here).
  Values, sizes and the final objective are exact integers.
"""
import math
import time

import numpy as np

NEG = np.iinfo(np.int64).min // 4


def bits(mask):
    while mask:
        low = mask & -mask
        yield low.bit_length() - 1
        mask ^= low


def prepare(data, reduced):
    if any(data.prerequisites) or any(data.conflicts) or any(data.costs):
        raise NotImplementedError('prerequisites, conflicts and penalties are not supported')
    unit = 0
    sizes = [int(s * data._size_scale) for s in data.sizes]
    for s in sizes:
        unit = math.gcd(unit, s)
    budget = int(data.budget * data._size_scale) // unit
    queries = []
    for qid, frequency, baseline, plans in reduced:
        options = []
        for cost, pid, required in plans:
            gain = frequency * (baseline - cost) * data._scale
            if gain.denominator != 1:
                raise ValueError('non-integral scaled gain')
            if gain > 0:
                options.append((int(gain), required, pid))
        if options:
            queries.append((qid, options))
    names = sorted(data.resource_limits)
    return dict(queries=queries, size=[s // unit for s in sizes], budget=budget, unit=unit,
                resources=[tuple(data.resources[k][i] for k in names) for i in range(data.n)],
                limits=tuple(data.resource_limits[k] for k in names), names=names)


def units(inst, mask):
    size = inst['size']
    return sum(size[i] for i in bits(mask))


def resource_use(inst, mask):
    return tuple(sum(inst['resources'][i][k] for i in bits(mask)) for k in range(len(inst['limits'])))


def resources_slack(inst):
    """True when no selection within the budget can exceed any resource limit:
    the largest usage reachable is bounded by a fractional knapsack."""
    used = 0
    for _, options in inst['queries']:
        for _, required, _ in options:
            used |= required
    for k, limit in enumerate(inst['limits']):
        items = sorted(((inst['resources'][i][k], inst['size'][i]) for i in bits(used)
                        if inst['resources'][i][k] > 0), key=lambda x: -x[0] / x[1])
        room, reach = inst['budget'], 0.0
        for r, s in items:
            if s <= room:
                room -= s
                reach += r
            else:
                reach += r * room / s
                break
        if math.floor(reach + 1e-9) > limit:
            return False
    return True


def components(inst):
    parent = {}

    def find(a):
        parent.setdefault(a, a)
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    for _, options in inst['queries']:
        members = [i for _, r, _ in options for i in bits(r)]
        for i in members[1:]:
            parent[find(i)] = find(members[0])
        find(members[0])
    groups = {}
    for q, (_, options) in enumerate(inst['queries']):
        groups.setdefault(find(next(bits(options[0][1]))), []).append(q)
    return list(groups.values())


def component_points(inst, qs):
    """All non-dominated (units, value, mask, choices) of a small component."""
    states = {0: (0, ())}
    budget = inst['budget']
    for q in qs:
        nxt = dict(states)
        for mask, (value, choice) in states.items():
            for gain, required, pid in inst['queries'][q][1]:
                union = mask | required
                if units(inst, union) > budget:
                    continue
                v = value + gain
                if union not in nxt or nxt[union][0] < v:
                    nxt[union] = (v, choice + ((q, pid),))
        states = nxt
    best = {}
    for mask, (value, choice) in states.items():
        u = units(inst, mask)
        if u not in best or value > best[u][0]:
            best[u] = (value, mask, choice)
    points, top = [], -1
    for u in sorted(best):
        value, mask, choice = best[u]
        if value > top:  # strictly more value for more storage
            points.append((u, value, mask, choice))
            top = value
    return points


def knapsack(inst, groups):
    """G[u]: best value of the small components using exactly u units (NEG if none),
    with per-group choices for reconstruction."""
    B = inst['budget']
    G = np.full(B + 1, NEG, dtype=np.int64)
    G[0] = 0
    picks = []
    for points in groups:
        new = G.copy()
        pick = np.full(B + 1, -1, dtype=np.int16)
        for k, (u, value, _, _) in enumerate(points):
            if u == 0 or u > B:
                continue
            cand = np.full(B + 1, NEG, dtype=np.int64)
            cand[u:] = np.where(G[:B + 1 - u] > NEG, G[:B + 1 - u] + value, NEG)
            better = cand > new
            new = np.where(better, cand, new)
            pick = np.where(better, k, pick)
        picks.append(pick)
        G = new
    return G, picks


def reconstruct(groups, picks, G, u):
    mask, choices = 0, ()
    for points, pick in zip(reversed(groups), reversed(picks)):
        k = int(pick[u])
        if k >= 0:
            pu, _, pm, pc = points[k]
            mask |= pm
            choices += pc
            u -= pu
    return mask, choices


class Search:
    """Branch and bound over the plan choices of the large components."""

    MARGIN = 1e-9

    def __init__(self, inst, qs, G):
        self.inst = inst
        self.qs = qs
        self.opts = [inst['queries'][q][1] for q in qs]
        self.size = inst['size']
        self.B = inst['budget']
        # small part: best value within u units (prefix max of G) and the
        # smallest u reaching it, for the lexicographic (value, -storage) order
        self.G = G
        best_v = np.maximum.accumulate(G)
        self.small_value = best_v
        first = np.zeros(self.B + 1, dtype=np.int64)
        arg = 0
        for u in range(self.B + 1):
            if G[u] > G[arg]:
                arg = u
            first[u] = arg
        self.small_units = first
        self.units_axis = np.arange(self.B + 1, dtype=np.float64)
        self.Gf = np.where(G > NEG, G.astype(np.float64), -np.inf)
        users = {}
        for k, options in enumerate(self.opts):
            for _, required, _ in options:
                for i in bits(required):
                    users.setdefault(i, []).append(k)
        self.users = users
        self.plan_bits = [[(gain, required, list(bits(required)), pid) for gain, required, pid in options]
                          for options in self.opts]
        self.best = None
        self.nodes = 0
        self.max_gain = max(max(g for g, _, _ in o) for o in self.opts)

    def small_term(self, lam):
        return float(np.max(self.Gf - lam * self.units_axis))

    def coefficients(self, free, have):
        """Per free query, its plans as (gain, price per unit multiplier): every
        not-yet-paid index's storage split evenly among the free queries that
        can still use it. Any such split gives a valid bound."""
        alive = {}
        for k in free:
            for _, _, members, _ in self.plan_bits[k]:
                for i in members:
                    if not (have >> i & 1):
                        alive.setdefault(i, set()).add(k)
        share = {i: self.size[i] / len(ks) for i, ks in alive.items()}
        rows = []
        for k in free:
            rows.append([(float(gain), sum(share[i] for i in members if not (have >> i & 1)))
                         for gain, _, members, _ in self.plan_bits[k]])
        return rows

    def bound_at(self, lam, rows, have_units, value):
        total = value + lam * (self.B - have_units) + self.small_term(lam)
        for plans in rows:
            best = 0.0
            for gain, price in plans:
                v = gain - lam * price
                if v > best:
                    best = v
            total += best
        return total

    def bound(self, free, have, have_units, value, hint):
        rows = self.coefficients(free, have)
        f = lambda x: self.bound_at(x, rows, have_units, value)
        if hint is not None:
            # local search around the parent's multiplier
            best_x, best = hint, f(hint)
            step = 0.25
            for _ in range(6):
                improved = False
                for x in (best_x * (1 - step), best_x * (1 + step)):
                    v = f(x)
                    if v < best:
                        best, best_x, improved = v, x, True
                if not improved:
                    step /= 2
            return best, best_x
        lo, hi = 0.0, float(self.max_gain)
        a, b = lo + (hi - lo) * 0.381966, lo + (hi - lo) * 0.618034
        fa, fb = f(a), f(b)
        for _ in range(60):
            if fa <= fb:
                hi, b, fb = b, a, fa
                a = lo + (hi - lo) * 0.381966
                fa = f(a)
            else:
                lo, a, fa = a, b, fb
                b = lo + (hi - lo) * 0.618034
                fb = f(b)
            if hi - lo < 1e-9 * (1 + hi):
                break
        x = (lo + hi) / 2
        return min(fa, fb, f(x), f(0.0)), x

    def leaf(self, have, have_units, value, choices):
        left = self.B - have_units
        small_v = int(self.small_value[left])
        small_u = int(self.small_units[left])
        key = (value + small_v, -(have_units + small_u))
        if self.best is None or key > self.best[0]:
            self.best = (key, have, small_u, choices)

    def run(self, deadline=None):
        gains = [max(g for g, _, _ in o) for o in self.opts]
        self.order = sorted(range(len(self.opts)), key=lambda k: -gains[k])
        self.deadline = deadline
        self._dfs(0, frozenset(self.order), 0, 0, 0, (), None)
        return self.best

    def _dfs(self, depth, free, have, have_units, value, choices, hint):
        self.nodes += 1
        if self.deadline and time.monotonic() > self.deadline:
            raise TimeoutError('branch and bound exceeded its time limit')
        ub, hint = self.bound(free, have, have_units, value, hint)
        if self.best is not None and ub < self.best[0][0] * (1 - self.MARGIN):
            return
        if depth == len(self.order):
            self.leaf(have, have_units, value, choices)
            return
        k = self.order[depth]
        rest = free - {k}
        branches = []
        for gain, required, members, pid in self.plan_bits[k]:
            new = sum(self.size[i] for i in members if not (have >> i & 1))
            if have_units + new <= self.B:
                branches.append((-(gain / (1 + new)), gain, required, new, pid))
        branches.sort()
        for _, gain, required, new, pid in branches:
            self._dfs(depth + 1, rest, have | required, have_units + new, value + gain,
                      choices + ((self.qs[k], pid),), hint)
        self._dfs(depth + 1, rest, have, have_units, value, choices, hint)


def solve(data, reduced, enumerate_limit=4096, deadline=None):
    started = time.monotonic()
    inst = prepare(data, reduced)
    slack = resources_slack(inst)
    comps = components(inst)
    small, large = [], []
    for qs in comps:
        product = 1
        for q in qs:
            product *= len(inst['queries'][q][1]) + 1
        (small if product <= enumerate_limit else large).append(qs)
    groups = [component_points(inst, qs) for qs in small]
    G, picks = knapsack(inst, groups)
    stats = dict(components=len(comps), small_components=len(small),
                 large_components=[len(qs) for qs in large], resources_slack=slack)
    if large:
        qs = [q for c in large for q in c]
        search = Search(inst, qs, G)
        key, have, small_u, choices = search.run(deadline)
        stats['nodes'] = search.nodes
        small_mask, small_choices = reconstruct(groups, picks, G, small_u)
        mask, choices = have | small_mask, choices + small_choices
    else:
        u = int(np.argmax(G))
        mask, choices = reconstruct(groups, picks, G, u)
    value = sum(next(g for g, _, p in inst['queries'][q][1] if p == pid) for q, pid in choices)
    stats['seconds'] = time.monotonic() - started
    use = resource_use(inst, mask)
    stats['resources'] = dict(zip(inst['names'], use))
    if not all(a <= b for a, b in zip(use, inst['limits'])):
        raise NotImplementedError('relaxed optimum violates a resource limit: ' + str(stats['resources']))
    return dict(value=value, units=units(inst, mask), mask=mask, choices=choices, stats=stats, inst=inst)
