"""Exact index selection without a solver (Lagrangian branch and bound).

After the exact plan-choice reduction, each query takes at most one positive
plan; the deployed set is the union of the chosen plans' (closed) indexes;
storage <= budget. Maximize the total gain.

Structure: independent components (no shared index) are coupled only through
the budget. Small components are enumerated and merged by an exact knapsack DP
G[u] (best value using exactly u storage units). The large components are
solved by branch and bound on index variables with this relaxation:

    L(pi, lam) = lam*B + small(lam)
               + sum_q max(0, max_p (g_p - sum_{i in p} pi_{p,i}))
               + sum_{i free} max(0, sum_p pi_{p,i} - lam*s_i)
               + sum_{i forced in} (sum_p pi_{p,i} - lam*s_i)
    small(lam) = max_u (G[u] - lam*u)

It relaxes y_p <= x_i (multipliers pi >= 0) and the budget (lam >= 0); for
every pi >= 0, lam >= 0 it bounds the best completion of the node from above.
A node is cut only when L < incumbent - margin (margin far above float error);
values are integers and the final objective is recomputed exactly.
"""
import time

import numpy as np

import opt_bb as base


class LagrangianBB:
    def __init__(self, inst, qs, G, deadline=None):
        self.deadline = deadline
        self.B = inst['budget']
        size = inst['size']
        plans, owner, edges_p, edges_i = [], [], [], []
        local = {}
        for k, q in enumerate(qs):
            for gain, required, pid in inst['queries'][q][1]:
                p = len(plans)
                plans.append((gain, required, pid, q))
                owner.append(k)
                for i in base.bits(required):
                    local.setdefault(i, len(local))
                    edges_p.append(p)
                    edges_i.append(local[i])
        self.plans = plans
        self.P, self.Q, self.M = len(plans), len(qs), len(local)
        self.global_index = sorted(local, key=local.get)
        self.s = np.array([size[i] for i in self.global_index], dtype=np.float64)
        self.s_int = [size[i] for i in self.global_index]
        self.g = np.array([p[0] for p in plans], dtype=np.float64)
        self.g_int = [p[0] for p in plans]
        self.owner = np.array(owner)
        # one multiplier per (query, index): a query uses an index through at
        # most one chosen plan, so sum_{p of q using i} y_p <= x_i is valid
        pair = {}
        pe_plan, pe_pair = [], []
        for p, i in zip(edges_p, edges_i):
            key = (owner[p], i)
            pair.setdefault(key, len(pair))
            pe_plan.append(p)
            pe_pair.append(pair[key])
        self.K = len(pair)
        self.pair_q = np.array([q for q, _ in sorted(pair, key=pair.get)])
        self.pair_i = np.array([i for _, i in sorted(pair, key=pair.get)])
        self.ep = np.array(pe_plan)
        self.epair = np.array(pe_pair)
        self.ei = np.array(edges_i)
        self.E = len(self.ep)
        self.plan_idx = [[] for _ in plans]
        for e, (p, i) in enumerate(zip(edges_p, edges_i)):
            self.plan_idx[p].append(i)
        self.plan_mask = [sum(1 << i for i in idx) for idx in self.plan_idx]
        self.idx_plans = [[] for _ in range(self.M)]
        for p, idx in enumerate(self.plan_idx):
            for i in idx:
                self.idx_plans[i].append(p)
        # query segments for per-query maxima (plans are grouped by query)
        self.qstart = np.searchsorted(self.owner, np.arange(self.Q))
        # small components
        self.G = G
        self.Gf = np.where(G > base.NEG, G.astype(np.float64), -np.inf)
        self.axis = np.arange(self.B + 1, dtype=np.float64)
        self.small_best = np.maximum.accumulate(G)
        first, arg = np.zeros(self.B + 1, dtype=np.int64), 0
        for u in range(self.B + 1):
            if G[u] > G[arg]:
                arg = u
            first[u] = arg
        self.small_units = first
        self.best = None  # (value, -units, plan list, units)
        self.nodes = 0
        self.max_gain = float(self.g.max())

    # ---------- exact evaluation ----------
    def evaluate(self, chosen_mask):
        """Exact value of deploying the local index set chosen_mask: every query
        takes its best plan inside it; the small part uses the rest."""
        units = sum(self.s_int[i] for i in base.bits(chosen_mask))
        if units > self.B:
            return None
        value, picks = 0, []
        for k in range(self.Q):
            lo = self.qstart[k]
            hi = self.qstart[k + 1] if k + 1 < self.Q else self.P
            best = None
            for p in range(lo, hi):
                if self.plan_mask[p] & chosen_mask == self.plan_mask[p]:
                    if best is None or self.g_int[p] > self.g_int[best]:
                        best = p
            if best is not None:
                value += self.g_int[best]
                picks.append(best)
        used = 0
        for p in picks:
            used |= self.plan_mask[p]
        units = sum(self.s_int[i] for i in base.bits(used))  # drop unused indexes
        left = self.B - units
        total = value + int(self.small_best[left])
        small_u = int(self.small_units[left])
        return total, -(units + small_u), picks, used, small_u

    def offer(self, chosen_mask):
        r = self.evaluate(chosen_mask)
        if r is None:
            return
        if self.best is None or r[:2] > self.best[:2]:
            self.best = r

    # ---------- relaxation ----------
    def lagrangian(self, pi, lam, active, f1, free):
        red = self.g - np.bincount(self.ep, weights=pi[self.epair], minlength=self.P)
        red = np.where(active, red, -np.inf)
        qmax = np.maximum.reduceat(red, self.qstart)
        qterm = np.maximum(qmax, 0.0)
        S = np.bincount(self.pair_i, weights=pi, minlength=self.M) - lam * self.s
        xterm = np.where(free, np.maximum(S, 0.0), 0.0) + np.where(f1, S, 0.0)
        small = self.Gf - lam * self.axis
        su = int(np.argmax(small))
        L = lam * self.B + float(small[su]) + float(qterm.sum()) + float(xterm.sum())
        y = np.zeros(self.P, dtype=bool)
        for k in np.nonzero(qmax > 0)[0]:
            lo = self.qstart[k]
            hi = self.qstart[k + 1] if k + 1 < self.Q else self.P
            y[lo + int(np.argmax(red[lo:hi]))] = True
        x = f1 | (free & (S > 0))
        return L, y, x, su

    def subgradient(self, y, x, active):
        z = np.zeros(self.K)
        chosen = y[self.ep]
        z[self.epair[chosen]] = 1.0
        grad = x[self.pair_i].astype(np.float64) - z
        return grad

    def optimize(self, pi, lam, active, f1, free, iters, target):
        """Projected subgradient on pi with Polyak steps; lam by golden search."""
        best = (np.inf, pi, lam)
        theta = 1.0
        for it in range(iters):
            if it % 15 == 0:
                lam = self.line(pi, lam, active, f1, free)
            L, y, x, su = self.lagrangian(pi, lam, active, f1, free)
            if L < best[0]:
                best = (L, pi.copy(), lam)
            if target is not None and L < target:
                break
            grad = self.subgradient(y, x, active)
            norm = float(np.count_nonzero(grad))  # entries are -1, 0 or 1
            if not np.isfinite(norm) or norm == 0:
                break
            goal = target if target is not None else L * (1 - 1e-4)
            step = theta * max(L - goal, 1e-6 * L) / norm
            pi = np.maximum(pi - step * grad, 0.0)
            if it % 40 == 39:
                theta *= 0.7
        return best

    def line(self, pi, lam, active, f1, free):
        f = lambda v: self.lagrangian(pi, v, active, f1, free)[0]
        lo, hi = 0.0, max(2 * lam, self.max_gain / max(1.0, float(self.s.min())))
        a, b = lo + (hi - lo) * 0.382, lo + (hi - lo) * 0.618
        fa, fb = f(a), f(b)
        for _ in range(25):
            if fa <= fb:
                hi, b, fb = b, a, fa
                a = lo + (hi - lo) * 0.382
                fa = f(a)
            else:
                lo, a, fa = a, b, fb
                b = lo + (hi - lo) * 0.618
                fb = f(b)
        return (lo + hi) / 2

    # ---------- primal heuristic ----------
    def heuristic(self, y, active, f1_mask):
        """Start from the Lagrangian choice, trim to the budget, then local search:
        for each query try every active plan (and none), accepting moves that
        raise large value + best small value for the storage left."""
        size = self.s_int
        choice = [-1] * self.Q
        for p in np.nonzero(y)[0]:
            choice[int(self.owner[p])] = int(p)
        count = [0] * self.M
        units = 0
        for i in base.bits(f1_mask):
            count[i] += 1
            units += size[i]
        def add(p):
            nonlocal units
            for i in self.plan_idx[p]:
                if count[i] == 0:
                    units += size[i]
                count[i] += 1
        def remove(p):
            nonlocal units
            for i in self.plan_idx[p]:
                count[i] -= 1
                if count[i] == 0:
                    units -= size[i]
        for p in choice:
            if p >= 0:
                add(p)
        def unique_units(p):
            return sum(size[i] for i in self.plan_idx[p] if count[i] == 1)
        # trim: drop the plan with the least gain per unique unit
        while units > self.B:
            live = [k for k in range(self.Q) if choice[k] >= 0]
            if not live:
                return
            k = min(live, key=lambda k: self.g_int[choice[k]] / (1 + unique_units(choice[k])))
            remove(choice[k])
            choice[k] = -1
        small = self.small_best
        def total():
            return sum(self.g_int[p] for p in choice if p >= 0) + int(small[self.B - units])
        current = total()
        act = [[p for p in range(self.qstart[k], self.qstart[k + 1] if k + 1 < self.Q else self.P) if active[p]]
               for k in range(self.Q)]
        improved = True
        rounds = 0
        while improved and rounds < 20:
            improved = False
            rounds += 1
            for k in range(self.Q):
                cur = choice[k]
                if cur >= 0:
                    remove(cur)
                base_units = units
                best_delta, best_p = 0, cur
                cur_gain = self.g_int[cur] if cur >= 0 else 0
                for p in [-1] + act[k]:
                    if p == cur:
                        continue
                    if p >= 0:
                        new_units = base_units + sum(size[i] for i in self.plan_idx[p] if count[i] == 0)
                        if new_units > self.B:
                            continue
                        gain = self.g_int[p]
                    else:
                        new_units, gain = base_units, 0
                    # value of this query plus the small part for what is left
                    cur_units = base_units + (sum(size[i] for i in self.plan_idx[cur] if count[i] == 0) if cur >= 0 else 0)
                    delta = (gain + int(small[self.B - new_units])) - (cur_gain + int(small[self.B - cur_units]))
                    if delta > best_delta:
                        best_delta, best_p = delta, p
                if best_p >= 0:
                    add(best_p)
                choice[k] = best_p
                if best_p != cur:
                    improved = True
        mask = f1_mask
        for p in choice:
            if p >= 0:
                mask |= self.plan_mask[p]
        self.offer(mask)

    # ---------- branch and bound ----------
    def solve(self):
        active = np.ones(self.P, dtype=bool)
        f1 = np.zeros(self.M, dtype=bool)
        free = np.ones(self.M, dtype=bool)
        users = np.bincount(self.pair_i, minlength=self.M).astype(np.float64)
        lam = self.max_gain / float(self.s.sum())
        lam = self.line(np.zeros(self.K), lam, active, f1, free)
        pi = lam * self.s[self.pair_i] / users[self.pair_i]
        L, y, _, _ = self.lagrangian(pi, lam, active, f1, free)
        self.heuristic(y, active, 0)
        L, pi, lam = self.optimize(pi, lam, active, f1, free, 600, None)
        self.root_bound = L
        _, y, _, _ = self.lagrangian(pi, lam, active, f1, free)
        self.heuristic(y, active, 0)
        self._node(pi, lam, active, f1, free, 0)
        return self.best

    def _node(self, pi, lam, active, f1, free, f1_mask):
        self.nodes += 1
        if self.deadline and time.monotonic() > self.deadline:
            raise TimeoutError('branch and bound exceeded its time limit')
        f1_units = float(self.s[f1].sum())
        if f1_units > self.B:
            return
        target = self.best[0] if self.best else None
        L, pi, lam = self.optimize(pi, lam, active, f1, free, 60 if self.nodes > 1 else 0, target)
        if self.nodes == 1:
            L, _, _, _ = self.lagrangian(pi, lam, active, f1, free)
        margin = 1e-9 * abs(target) if target else 0
        if target is not None and L < target - margin:
            return
        Lv, y, x, _ = self.lagrangian(pi, lam, active, f1, free)
        self.heuristic(y, active, f1_mask)
        # reduced-cost fixing of free indexes: forcing x_i = 1 / 0
        target = self.best[0]
        margin = 1e-9 * abs(target)
        S = np.bincount(self.pair_i, weights=pi, minlength=self.M) - lam * self.s
        cand = np.nonzero(free & np.isin(np.arange(self.M), self.ei[active[self.ep]]))[0]
        if len(cand) == 0:
            self.offer(f1_mask)
            return
        # forcing i in costs max(0,-S_i): if that alone cuts, i is out
        out = cand[(S[cand] < 0) & (Lv - (-S[cand]) < target - margin)]
        # forcing i out loses S_i (>0) plus the gain of plans needing it (bounded by
        # dropping S_i only, which is valid: L(x_i=0) <= L - S_i when S_i > 0)
        must = cand[(S[cand] > 0) & (Lv - S[cand] < target - margin)]
        if len(out) or len(must):
            active2 = active.copy()
            for i in out:
                active2[self.idx_plans[i]] = False
            free2, f12 = free.copy(), f1.copy()
            free2[out] = False
            free2[must] = False
            f12[must] = True
            mask2 = f1_mask
            for i in must:
                mask2 |= 1 << int(i)
            return self._node(pi, lam, active2, f12, free2, mask2)
        # branch on the free index with the largest storage used by y
        used = np.zeros(self.M, dtype=bool)
        used[self.ei[y[self.ep]]] = True
        pool = np.nonzero(used & free)[0]
        if len(pool) == 0:
            pool = cand
        i = int(pool[np.argmax(self.s[pool])])
        # x_i = 1 branch
        free1, f11 = free.copy(), f1.copy()
        free1[i], f11[i] = False, True
        self._node(pi.copy(), lam, active, f11, free1, f1_mask | (1 << i))
        # x_i = 0 branch
        active0 = active.copy()
        active0[self.idx_plans[i]] = False
        free0 = free.copy()
        free0[i] = False
        self._node(pi.copy(), lam, active0, f1, free0, f1_mask)


def solve(data, reduced, deadline=None, enumerate_limit=4096):
    started = time.monotonic()
    inst = base.prepare(data, reduced)
    slack = base.resources_slack(inst)
    comps = base.components(inst)
    small, large = [], []
    for qs in comps:
        product = 1
        for q in qs:
            product *= len(inst['queries'][q][1]) + 1
        (small if product <= enumerate_limit else large).append(qs)
    groups = [base.component_points(inst, qs) for qs in small]
    G, picks = base.knapsack(inst, groups)
    stats = dict(components=len(comps), small_components=len(small),
                 large_components=[len(qs) for qs in large], resources_slack=slack)
    if large:
        bb = LagrangianBB(inst, [q for c in large for q in c], G, deadline)
        total, neg_units, plan_ids, used, small_u = bb.solve()
        stats.update(nodes=bb.nodes, root_bound=bb.root_bound)
        small_mask, small_choices = base.reconstruct(groups, picks, G, small_u)
        mask = small_mask
        for i in base.bits(used):
            mask |= 1 << bb.global_index[i]
        choices = small_choices + tuple((bb.plans[p][3], bb.plans[p][2]) for p in plan_ids)
    else:
        u = int(np.argmax(G))
        mask, choices = base.reconstruct(groups, picks, G, u)
    stats['seconds'] = time.monotonic() - started
    use = base.resource_use(inst, mask)
    stats['resources'] = dict(zip(inst['names'], use))
    if not all(a <= b for a, b in zip(use, inst['limits'])):
        raise NotImplementedError('relaxed optimum violates a resource limit: ' + str(stats['resources']))
    return dict(mask=mask, choices=choices, stats=stats, inst=inst)
