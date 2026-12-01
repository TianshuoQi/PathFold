"""Greedy-1k vs the solver-free exact OPT on labserver: one core, from zero
(priced model in memory -> selection), alternating, median of 3.
OPT = _Problem build + exact plan-choice reduction + opt_lag.solve
(components, small-component enumeration + knapsack DP, Lagrangian branch and
bound). Checked afterwards (untimed) against the CP-SAT-certified optimum."""
import copy, json, os, sys, time
from datetime import datetime, timezone
from fractions import Fraction
from pathlib import Path
from statistics import median

R, out, cpu = Path(sys.argv[1]), Path(sys.argv[2]), int(sys.argv[3])
sys.path.insert(0, str(Path(__file__).parent))
from selection.optimizer import _Problem, optimize_lean
import selection.exact as ex
import opt_lag
assert os.sched_getaffinity(0) == {cpu}
out.mkdir(parents=True, exist_ok=True)


def log(stage, **f):
    print(json.dumps(dict(stage=stage, utc=datetime.now(timezone.utc).isoformat(), **f)), flush=True)


def opt(problem):
    d = _Problem(problem)
    reduced, _ = ex._reduce_plan_choices(d)
    r = opt_lag.solve(d, reduced)
    return d, r


summary = dict(host=os.uname().nodename, cpu=cpu, repeats=3, cases={},
               protocol='from zero, one core; OPT = solver-free exact algorithm (opt_lag)')
for ds, root, budgets in (('lsqb', R / 'lab-lsqb', (1, 2, 4, 8, 16)), ('bi', R / 'lab-bi256', (4, 8, 16, 32, 64))):
    for mb in budgets:
        b = mb * 1_000_000
        model = json.loads((root / 'problems' / f'{b}.json').read_text())
        model['budget_bytes'] = b
        cp = json.loads((root / 'select-opt' / str(b) / 'selection.json').read_text())
        gr = json.loads((root / 'select-greedy1k' / str(b) / 'selection.json').read_text())
        samples = []
        for repeat in range(1, 4):
            cur = copy.deepcopy(model)
            t = time.monotonic(); g = optimize_lean(cur, max_heuristic_evaluations=1000); gt = time.monotonic() - t
            cur = copy.deepcopy(model)
            t = time.monotonic(); d, r = opt(cur); ot = time.monotonic() - t
            obj = d.objective(r['mask'])
            assert not d.violations(r['mask']), (ds, mb, 'violations')
            assert obj == Fraction(cp['objective']), (ds, mb, 'OPT differs from the certified optimum')
            assert Fraction(g['objective']) == Fraction(gr['objective']), (ds, mb, 'Greedy')
            selected = sorted(d.ids[i] for i in range(d.n) if r['mask'] >> i & 1)
            s = dict(repeat=repeat, greedy_seconds=gt, opt_seconds=ot, nodes=r['stats'].get('nodes'),
                     opt_size_mb=float(d.size(r['mask'])) / 1e6, opt_indexes=len(selected),
                     same_set_as_cpsat=selected == sorted(cp['selected']), resources=r['stats']['resources'])
            samples.append(s)
            log('sample', case=f'{ds}-{mb}mb', **s)
        case = dict(samples=samples, median_greedy_seconds=median(x['greedy_seconds'] for x in samples),
                    median_opt_seconds=median(x['opt_seconds'] for x in samples),
                    objective=str(obj), greedy_over_opt=float(Fraction(gr['objective']) / obj), selected=selected)
        summary['cases'][f'{ds}-{mb}mb'] = case
        (out / 'results.json').write_text(json.dumps(summary, indent=2))
        log('case_done', case=f'{ds}-{mb}mb', greedy_s=case['median_greedy_seconds'], opt_s=case['median_opt_seconds'])
summary['complete'] = True
(out / 'results.json').write_text(json.dumps(summary, indent=2))
log('complete')
