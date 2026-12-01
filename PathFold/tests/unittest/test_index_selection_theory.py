"""Independent exact oracles for the selection proofs, not production imports.

Run: python3 -m unittest discover -s tests/unittest -p test_index_selection_theory.py
"""

from dataclasses import dataclass
from fractions import Fraction as F
from itertools import combinations
import random
import unittest


@dataclass(frozen=True)
class Item:
    size: int
    gain: F


def subsets(n):
    for mask in range(1 << n):
        yield frozenset(i for i in range(n) if mask & (1 << i))


def gain(items, chosen):
    return sum((items[i].gain for i in chosen), F(0))


def feasible(items, edges, budget, chosen):
    return (sum(items[i].size for i in chosen) <= budget
            and all(not {a, b} <= chosen for a, b in edges))


def exact_additive(items, edges, budget):
    return max((gain(items, s), tuple(sorted(s))) for s in subsets(len(items))
               if feasible(items, edges, budget, s))[0]


def density_order(items):
    return sorted(range(len(items)),
                  key=lambda i: (-items[i].gain / items[i].size,
                                 -items[i].gain, i))


def fractional_prefix(items, budget):
    prefix = []
    used = 0
    upper = F(0)
    for i in density_order(items):
        if used + items[i].size > budget:
            upper += items[i].gain * F(budget - used, items[i].size)
            break
        prefix.append(i)
        used += items[i].size
        upper += items[i].gain
    return frozenset(prefix), upper


def adjacency(n, edges):
    neighbors = [set() for _ in range(n)]
    for a, b in edges:
        neighbors[a].add(b)
        neighbors[b].add(a)
    return neighbors


def proper_coloring(items, edges, chosen, prefer_bipartite=False):
    neighbors = adjacency(len(items), edges)
    colors = {}
    if prefer_bipartite:
        bipartite = True
        for root in sorted(chosen):
            if root in colors:
                continue
            colors[root] = 0
            queue = [root]
            for v in queue:
                for w in neighbors[v] & chosen:
                    if w not in colors:
                        colors[w] = 1 - colors[v]
                        queue.append(w)
                    elif colors[w] == colors[v]:
                        bipartite = False
            if not bipartite:
                break
        if bipartite:
            return [frozenset(v for v in chosen if colors[v] == c)
                    for c in sorted(set(colors.values()))]
        colors = {}
    order = sorted(chosen,
                   key=lambda v: (-len(neighbors[v] & chosen),
                                  -items[v].gain, v))
    for v in order:
        occupied = {colors[w] for w in neighbors[v] if w in colors}
        c = 0
        while c in occupied:
            c += 1
        colors[v] = c
    return [frozenset(v for v in chosen if colors[v] == c)
            for c in sorted(set(colors.values()))]


def fill(items, edges, budget, seed):
    chosen = set(seed)
    for i in density_order(items):
        trial = chosen | {i}
        if feasible(items, edges, budget, trial):
            chosen = trial
    return frozenset(chosen)


def clique_upper(items, edges):
    neighbors = adjacency(len(items), edges)
    groups = []
    for v in range(len(items)):
        for group in groups:
            if group <= neighbors[v]:
                group.add(v)
                break
        else:
            groups.append({v})
    return sum((max(items[v].gain for v in c) for c in groups), F(0))


def scaled_knapsack(items, budget, epsilon):
    n = len(items)
    delta = epsilon * max(x.gain for x in items) / n
    # Immutable previous-row witnesses are deliberate: no overwritten parent
    # chain can accidentally choose an item more than once.
    states = {0: (0, ())}
    for i, item in enumerate(items):
        p = item.gain // delta
        next_states = dict(states)
        for old_profit, (old_size, old_set) in states.items():
            size = old_size + item.size
            target = old_profit + p
            if size <= budget and (target not in next_states
                                   or size < next_states[target][0]):
                next_states[target] = (size, old_set + (i,))
        states = next_states
    optimum_profit = max(states)
    return frozenset(states[optimum_profit][1]), delta, optimum_profit


def reference_selection(items, edges, budget, epsilon=None,
                        prefer_bipartite=False):
    # Tests supply already-preprocessed positive, individually feasible items.
    best_single = max(range(len(items)), key=lambda i: (items[i].gain, -i))
    prefix, upper = fractional_prefix(items, budget)
    if epsilon is None:
        intermediate = max([prefix, frozenset({best_single})],
                           key=lambda s: gain(items, s))
        alpha = F(1, 2)
    else:
        intermediate, delta, p_star = scaled_knapsack(items, budget, epsilon)
        alpha = 1 - epsilon
        upper = min(upper,
                    gain(items, intermediate) / (1 - epsilon),
                    gain(items, intermediate) + epsilon * items[best_single].gain,
                    delta * (p_star + len(items)))
    upper = min(upper, clique_upper(items, edges))
    groups = proper_coloring(items, edges, intermediate, prefer_bipartite)
    seeds = groups + [frozenset({best_single})]
    completed = [fill(items, edges, budget, seed) for seed in seeds]
    output = max(completed, key=lambda s: gain(items, s))
    ratio = max(alpha / len(groups), F(1, len(items)))
    return output, upper, ratio, groups


def closure(chosen, requirements):
    result = set(chosen)
    while True:
        expanded = result | {d for v in result for d in requirements.get(v, ())}
        if expanded == result:
            return frozenset(result)
        result = expanded


def plan_gain(chosen, plans, maintenance):
    by_query = {}
    for query, required, benefit in plans:
        if required <= chosen:
            by_query[query] = max(by_query.get(query, F(0)), benefit)
    return sum(by_query.values(), F(0)) - sum(
        (maintenance[v] for v in chosen), F(0))


def plan_upper(included, excluded, plans, maintenance):
    by_query = {}
    for query, required, benefit in plans:
        if not required & excluded:
            by_query[query] = max(by_query.get(query, F(0)), benefit)
    return sum(by_query.values(), F(0)) - sum(
        (maintenance[v] for v in included), F(0))


class IndexSelectionTheoryTest(unittest.TestCase):
    def test_wiki_example_and_stronger_upper_bounds(self):
        items = [Item(6, F(100)), Item(4, F(80)),
                 Item(4, F(70)), Item(6, F(90))]
        edges = {(0, 1), (1, 3)}
        selected, upper, ratio, groups = reference_selection(
            items, edges, 10, F(1, 10))
        self.assertEqual(gain(items, selected), 170)
        self.assertEqual(exact_additive(items, edges, 10), 170)
        self.assertEqual(upper, F(550, 3))
        self.assertEqual(gain(items, selected) / upper, F(51, 55))
        self.assertEqual(ratio, F(9, 20))
        self.assertEqual(len(groups), 2)

    def test_small_exhaustive_oracles_validate_both_additive_certificates(self):
        rng = random.Random(20261029)
        for case in range(180):
            n = rng.randint(1, 7)
            budget = rng.randint(3, 16)
            items = [Item(rng.randint(1, budget), F(rng.randint(1, 24), 2))
                     for _ in range(n)]
            edges = {(i, j) for i, j in combinations(range(n), 2)
                     if rng.random() < .35}
            optimum = exact_additive(items, edges, budget)
            for epsilon in (None, F(1, 3), F(2, 5)):
                for bipartite in (False, True):
                    with self.subTest(case=case, epsilon=epsilon,
                                      bipartite=bipartite):
                        selected, upper, ratio, _ = reference_selection(
                            items, edges, budget, epsilon, bipartite)
                        achieved = gain(items, selected)
                        self.assertTrue(feasible(items, edges, budget, selected))
                        self.assertLessEqual(achieved, optimum)
                        self.assertLessEqual(optimum, upper)
                        self.assertGreaterEqual(achieved, ratio * optimum)
                        self.assertGreaterEqual(achieved / upper, ratio)

    def test_zero_scaled_profits_preserve_zero_one_witnesses(self):
        items = [Item(1, F(1, 1000)), Item(1, F(1, 1000)), Item(1, F(10))]
        chosen, _, _ = scaled_knapsack(items, 3, F(1, 2))
        self.assertEqual(len(chosen), len(set(chosen)))
        self.assertIn(2, chosen)
        self.assertLessEqual(sum(items[i].size for i in chosen), 3)

    def test_crown_family_invalidates_uniform_constant_and_bfs_repairs_it(self):
        for k in (3, 4, 5, 6):
            # Numeric positions represent zero-padded lexical IDs:
            # 00:u1, 01:v1, 02:u2, 03:v2, ...
            items = [Item(1, F(1)) for _ in range(2 * k)]
            edges = {tuple(sorted((2 * i, 2 * j + 1)))
                     for i in range(k) for j in range(k) if i != j}
            old, _, _, groups = reference_selection(items, edges, 2*k, F(1, 10))
            self.assertEqual(len(groups), k)
            self.assertEqual(gain(items, old), 2)
            self.assertEqual(exact_additive(items, edges, 2*k), k)
            new, upper, _, groups = reference_selection(
                items, edges, 2*k, F(1, 10), True)
            self.assertEqual(len(groups), 2)
            self.assertEqual(gain(items, new), k)
            self.assertGreaterEqual(upper, k)

    def test_alternative_views_disprove_additive_savings(self):
        plans = [(0, frozenset({0}), F(10)), (0, frozenset({1}), F(10))]
        costs = [F(2), F(2)]
        self.assertEqual(plan_gain({0}, plans, costs), 8)
        self.assertEqual(plan_gain({0, 1}, plans, costs), 6)
        self.assertNotEqual(plan_gain({0, 1}, plans, costs), 8 + 8)

    def test_complementary_pair_disproves_submodularity_and_singleton_pruning(self):
        plans = [(0, frozenset({0, 1}), F(10))]
        costs = [F(0), F(0)]
        value = lambda s: plan_gain(s, plans, costs)
        self.assertEqual(value({0}), 0)
        self.assertEqual(value({1}), 0)
        self.assertEqual(value({0, 1}), 10)
        self.assertLess(value({1}) - value(set()), value({0, 1}) - value({0}))

    def test_negative_prerequisite_and_shared_cost_bundle_counterexamples(self):
        requirements = {1: {0}}
        plans = [(0, frozenset({1}), F(3))]
        costs = [F(1), F(0)]
        self.assertNotEqual(closure({1}, requirements), {1})
        self.assertEqual(plan_gain(closure({1}, requirements), plans, costs), 2)
        plans = [(0, frozenset({0, 1}), F(6)),
                 (1, frozenset({0, 2}), F(6))]
        costs = [F(10), F(0), F(0)]
        self.assertEqual(plan_gain({0, 1}, plans, costs), -4)
        self.assertEqual(plan_gain({0, 2}, plans, costs), -4)
        self.assertEqual(plan_gain({0, 1, 2}, plans, costs), 2)

    def test_density_only_has_no_positive_uniform_ratio(self):
        for k in (3, 10, 100):
            items = [Item(1, F(2)), Item(k, F(2*k - 1))]
            prefix, _ = fractional_prefix(items, k)
            self.assertEqual(gain(items, prefix), 2)
            fixed, _, _, _ = reference_selection(items, set(), k)
            self.assertEqual(gain(items, fixed), 2*k - 1)

    def test_general_node_upper_bounds_dominate_every_exact_completion(self):
        rng = random.Random(64021)
        for case in range(100):
            n = rng.randint(2, 7)
            items = [Item(rng.randint(1, 4), F(1)) for _ in range(n)]
            budget = rng.randint(1, 12)
            costs = [F(rng.randint(0, 6)) for _ in range(n)]
            plans = [(rng.randrange(3),
                      frozenset(rng.sample(range(n), rng.randint(1, min(3, n)))),
                      F(rng.randint(0, 15))) for _ in range(10)]
            edges = {(a, b) for a, b in combinations(range(n), 2)
                     if rng.random() < .2}
            requirements = {i: {i-1} for i in range(1, n) if rng.random() < .3}
            included = frozenset(i for i in range(n) if rng.random() < .2)
            excluded = frozenset(i for i in range(n) if i not in included
                                 and rng.random() < .3)
            upper = plan_upper(included, excluded, plans, costs)
            for selected in subsets(n):
                if (included <= selected and not selected & excluded
                        and closure(selected, requirements) == selected
                        and feasible(items, edges, budget, selected)):
                    self.assertGreaterEqual(upper, plan_gain(selected, plans, costs),
                                            msg=f"case {case}")

    def test_closure_include_and_reverse_exclusion_partition_feasible_sets(self):
        requirements = {1: {0}, 2: {1}, 3: {0}, 4: {3}}
        universe = [s for s in subsets(5) if closure(s, requirements) == s]
        for v in range(5):
            include = closure({v}, requirements)
            exclude = frozenset(w for w in range(5) if v in closure({w}, requirements))
            left = {s for s in universe if include <= s}
            right = {s for s in universe if not s & exclude}
            self.assertFalse(left & right)
            self.assertEqual(left | right, set(universe))

    def test_query_only_complete_bundle_scan_proves_one_over_query_count(self):
        rng = random.Random(91029)
        for case in range(150):
            n = rng.randint(2, 7)
            items = [Item(rng.randint(1, 4), F(0)) for _ in range(n)]
            budget = rng.randint(0, 12)
            edges = {(a, b) for a, b in combinations(range(n), 2)
                     if rng.random() < .25}
            requirements = {i: {i-1} for i in range(1, n) if rng.random() < .4}
            # Benefits already include each query's arrival rate. The third
            # query has rate zero and must never inflate the effective Q.
            rates = [F(3, 2), F(1, 4), F(0), F(2)]
            plans = []
            for _ in range(12):
                q = rng.randrange(len(rates))
                required = frozenset(rng.sample(range(n), rng.randint(1, min(3, n))))
                plans.append((q, required, rates[q] * rng.randint(0, 10)))
            costs = [F(0)] * n
            complete_feasible = [s for s in subsets(n)
                                 if closure(s, requirements) == s
                                 and feasible(items, edges, budget, s)]
            optimum = max(plan_gain(s, plans, costs) for s in complete_feasible)
            best = F(0)
            query_max = {}
            for q, required, benefit in plans:
                bundle = closure(required, requirements)
                if benefit > 0 and feasible(items, edges, budget, bundle):
                    best = max(best, plan_gain(bundle, plans, costs))
                    query_max[q] = max(query_max.get(q, F(0)), benefit)
            upper = sum(query_max.values(), F(0))
            count = len(query_max)
            with self.subTest(case=case):
                self.assertLessEqual(best, optimum)
                self.assertLessEqual(optimum, upper)
                self.assertLessEqual(upper, count * best)
                if count:
                    self.assertGreaterEqual(best, optimum / count)
                else:
                    self.assertEqual(optimum, 0)

    def test_query_only_best_seed_bound_is_tight_and_requires_complete_scan(self):
        for count in range(1, 7):
            plans = [(q, frozenset({q}), F(1)) for q in range(count)]
            costs = [F(0)] * count
            best = max(plan_gain(required, plans, costs)
                       for _, required, _ in plans)
            optimum = plan_gain(set(range(count)), plans, costs)
            self.assertEqual(best, optimum / count)
        # One query's omitted alternative makes the partial best seed arbitrarily
        # worse than 1/Q, even though Q=1 and there are no hard conflicts.
        plans = [(0, frozenset({0}), F(1)), (0, frozenset({1}), F(100))]
        self.assertLess(plan_gain({0}, plans, [F(0), F(0)]),
                        plan_gain({1}, plans, [F(0), F(0)]))

    def test_complete_pair_seed_scan_proves_min_two_queries_over_query_count(self):
        # This oracle uses sets and exhaustive feasible deployments, never
        # production integer masks, search order, pruning or certificates.
        rng = random.Random(20261031)
        for case in range(120):
            n = rng.randint(2, 7)
            items = [Item(rng.randint(1, 4), F(0)) for _ in range(n)]
            budget = rng.randint(0, 12)
            edges = {(a, b) for a, b in combinations(range(n), 2)
                     if rng.random() < .2}
            requirements = {i: {i-1} for i in range(1, n) if rng.random() < .3}
            plans = [(rng.randrange(5), frozenset(rng.sample(range(n), rng.randint(1, min(n, 3)))),
                      F(rng.randrange(0, 16), 3)) for _ in range(12)]
            costs = [F(0)] * n
            feasible_sets = [s for s in subsets(n) if closure(s, requirements) == s
                             and feasible(items, edges, budget, s)]
            optimum = max(plan_gain(s, plans, costs) for s in feasible_sets)
            bundles, queries = set(), set()
            for query, required, benefit in plans:
                bundle = closure(required, requirements)
                if feasible(items, edges, budget, bundle):
                    bundles.add(bundle)
                    if benefit > 0:
                        queries.add(query)
            seeds = set(bundles)
            seeds.update(a | b for a, b in combinations(bundles, 2)
                         if feasible(items, edges, budget, a | b))
            best = max([F(0)] + [plan_gain(seed, plans, costs) for seed in seeds])
            ratio = F(min(2, len(queries)), len(queries)) if queries else F(1)
            with self.subTest(case=case):
                self.assertLessEqual(best, optimum)
                self.assertGreaterEqual(best, ratio * optimum)
        # The pair-only theorem is tight; later augmentation can improve it.
        for count in range(2, 8):
            plans = [(q, frozenset({q}), F(1)) for q in range(count)]
            best_pair = max(plan_gain(a | b, plans, [F(0)] * count)
                            for a, b in combinations([p[1] for p in plans], 2))
            self.assertEqual(best_pair, F(2, count) * plan_gain(set(range(count)), plans, [F(0)] * count))


if __name__ == "__main__":
    unittest.main()
