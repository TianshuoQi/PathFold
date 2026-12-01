"""Legacy selection API. New query-rewrite workflows live in selection/."""
import argparse
from fractions import Fraction
import json
from pathlib import Path
import sys
if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from selection.optimizer import (_Problem, _number, _integer, _bits, _text,
    _plan_scope, _result, _general, _evaluate as evaluate)

def _independent(model, epsilon, max_dp_work, force_fast):
    retained = [i for i in range(model.n) if model.gains[i] > 0 and
                model.sizes[i] <= model.budget and not (model.conflicts[i] & (1 << i))]
    if not retained:
        return _result(model, 0, Fraction(), "independent_empty", {
            "structural_ratio": "1", "retained_count": 0,
            "assumptions": ["independent additive net gains", "no dependencies"]}, {})
    count = len(retained)
    maximum = max(retained, key=lambda i: (model.gains[i], -i))
    gmax = model.gains[maximum]
    density = sorted(retained, key=lambda i: (-model.gains[i] / model.sizes[i],
                                              -model.gains[i], model.ids[i]))
    fractional, remaining = Fraction(), model.budget
    for i in density:
        taken = min(remaining, model.sizes[i])
        fractional += model.gains[i] * taken / model.sizes[i]
        remaining -= taken
        if not remaining:
            break
    delta = epsilon * gmax / count
    scaled = {i: model.gains[i] // delta for i in retained}
    profit_sum = sum(scaled.values())
    work_bound = count * (profit_sum + 1)
    use_dp = not force_fast and work_bound <= max_dp_work
    if use_dp:
        # Each row is derived solely from the previous row, including zero
        # scaled profits; immutable masks make exact reconstruction explicit.
        states = {0: (Fraction(), 0)}
        transitions = 0
        for i in retained:
            updated = dict(states)
            for profit, (size, mask) in states.items():
                transitions += 1
                new_size = size + model.sizes[i]
                if new_size > model.budget:
                    continue
                new_profit, new_mask = profit + scaled[i], mask | (1 << i)
                old = updated.get(new_profit)
                if old is None or (new_size, new_mask) < old:
                    updated[new_profit] = (new_size, new_mask)
            states = updated
        pstar = max(states)
        intermediate = states[pstar][1]
        relaxation_ratio = 1 - epsilon
        intermediate_value = model.objective(intermediate)
        relaxed_upper = min(intermediate_value / (1 - epsilon),
                            intermediate_value + epsilon * gmax,
                            delta * (pstar + count))
        method = "independent_scaled_dp_coloring"
    else:
        # Stop at the first non-fitting item: skipping it invalidates the
        # simple half-fractional-knapsack proof used for this fallback.
        prefix, space = 0, Fraction()
        for i in density:
            if space + model.sizes[i] > model.budget:
                break
            prefix |= 1 << i
            space += model.sizes[i]
        intermediate = max((prefix, 1 << maximum),
                           key=lambda mask: (model.objective(mask), -mask))
        intermediate_value = model.objective(intermediate)
        relaxation_ratio = Fraction(1, 2)
        relaxed_upper = 2 * intermediate_value
        transitions, pstar = 0, None
        method = "independent_density_prefix_coloring"
    # Bipartite graphs have an inexpensive two-color certificate. Checking
    # them first avoids stable-order first-fit's arbitrarily bad crown family.
    colors, bipartite = {}, True
    for start in _bits(intermediate):
        if start in colors:
            continue
        colors[start] = 0
        pending = [start]
        while pending and bipartite:
            i = pending.pop()
            for neighbor in _bits(model.conflicts[i] & intermediate):
                if neighbor not in colors:
                    colors[neighbor] = 1 - colors[i]
                    pending.append(neighbor)
                elif colors[neighbor] == colors[i]:
                    bipartite = False
                    break
        if not bipartite:
            break
    if bipartite:
        groups = [sum((1 << i for i, color in colors.items() if color == c), 0)
                  for c in (0, 1)]
        groups = [group for group in groups if group]
        coloring = "bipartite"
    else:
        ordering = sorted(_bits(intermediate), key=lambda i: (
            -(model.conflicts[i] & intermediate).bit_count(), -model.gains[i], model.ids[i]))
        groups = []
        for i in ordering:
            for j, group in enumerate(groups):
                if not (model.conflicts[i] & group):
                    groups[j] |= 1 << i
                    break
            else:
                groups.append(1 << i)
        coloring = "degree_order_first_fit"
    # A partition into actual cliques is a safe conflict-only upper bound: an
    # independent selection contains at most one member of each clique.
    cliques = []
    for i in sorted(retained, key=lambda x: (-model.conflicts[x].bit_count(), model.ids[x])):
        for j, clique in enumerate(cliques):
            if model.conflicts[i] & clique == clique:
                cliques[j] |= 1 << i
                break
        else:
            cliques.append(1 << i)
    clique_upper = sum((max(model.gains[i] for i in _bits(clique))
                        for clique in cliques), Fraction())
    filled, best = [], 0
    for seed in groups + [1 << maximum]:
        selection, space = seed, model.size(seed)
        for i in density:
            bit = 1 << i
            if not (selection & bit) and not (model.conflicts[i] & selection) and space + model.sizes[i] <= model.budget:
                selection |= bit
                space += model.sizes[i]
        filled.append({"seed": [model.ids[i] for i in _bits(seed)],
                       "selected": [model.ids[i] for i in _bits(selection)],
                       "objective": _text(model.objective(selection))})
        if (model.objective(selection), -selection) > (model.objective(best), -best):
            best = selection
    beta = max(relaxation_ratio / len(groups), Fraction(1, count))
    result = _result(model, best, min(fractional, relaxed_upper, clique_upper), method, {
        "assumptions": ["independent additive net gains", "additive storage",
                        "no prerequisite dependencies", "only hard pair conflicts and storage budget"],
        "retained_count": count, "epsilon": _text(epsilon),
        "intermediate": [model.ids[i] for i in _bits(intermediate)],
        "intermediate_gain": _text(intermediate_value),
        "color_groups": [[model.ids[i] for i in _bits(group)] for group in groups],
        "q": len(groups), "coloring_method": coloring,
        "clique_partition": [[model.ids[i] for i in _bits(clique)] for clique in cliques],
        "clique_upper_bound": _text(clique_upper),
        "best_single": model.ids[maximum],
        "filled_seeds": filled, "structural_ratio": _text(beta),
        "fractional_upper_bound": _text(fractional),
        "knapsack_upper_bound": _text(relaxed_upper),
        "scaled_delta": _text(delta) if use_dp else None,
        "scaled_optimum": pstar,
        "fallback_reason": None if use_dp else ("requested fast method" if force_fast else "scaled DP work estimate exceeds max_dp_work")},
        {"dp_work_upper_bound": work_bound, "dp_transitions": transitions,
         "max_dp_work": max_dp_work})
    result["guarantee"]["structural_ratio"] = _text(beta)
    return result


def optimize(problem, *, algorithm="auto", epsilon="0.1", max_nodes=100000,
             max_dp_work=2000000, max_heuristic_evaluations=10000):
    """Return a feasible selection and an exact model-relative objective bound.

    auto uses the wiki algorithm for independent gains without dependencies;
    its explicit density-prefix fallback keeps a weaker proved ratio. All other
    cases use bounded branch-and-bound. Zero work limits mean zero work, never
    unbounded work; a stopped search keeps a sound frontier upper bound.
    """
    model = _Problem(problem)
    eps = _number(epsilon, "epsilon")
    if not 0 < eps < 1:
        raise ValueError("epsilon must be strictly between zero and one")
    _integer(max_nodes, "max_nodes")
    _integer(max_dp_work, "max_dp_work")
    _integer(max_heuristic_evaluations, "max_heuristic_evaluations")
    if algorithm not in ("auto", "wiki", "fast", "branch_and_bound"):
        raise ValueError("unknown selection algorithm")
    additive = model.mode == "independent" and not model.has_dependencies
    if algorithm in ("wiki", "fast") and not additive:
        raise ValueError("wiki/fast require independent gains without dependencies")
    if additive and algorithm != "branch_and_bound":
        return _independent(model, eps, max_dp_work, algorithm == "fast")
    return _general(model, max_nodes, max_heuristic_evaluations)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("problem")
    parser.add_argument("output")
    parser.add_argument("--algorithm", choices=("auto", "wiki", "fast", "branch_and_bound"), default="auto")
    parser.add_argument("--epsilon", default="0.1")
    parser.add_argument("--max-nodes", type=int, default=100000)
    parser.add_argument("--max-dp-work", type=int, default=2000000)
    parser.add_argument("--max-heuristic-evaluations", type=int, default=10000)
    args = parser.parse_args(argv)
    with Path(args.problem).open() as stream:
        problem = json.load(stream, parse_float=str)
    result = optimize(problem, algorithm=args.algorithm, epsilon=args.epsilon,
                      max_nodes=args.max_nodes, max_dp_work=args.max_dp_work,
                      max_heuristic_evaluations=args.max_heuristic_evaluations)
    Path(args.output).write_text(json.dumps(result, indent=2, allow_nan=False) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
