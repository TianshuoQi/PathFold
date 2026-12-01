"""LSQB (random history): Greedy-1k vs the exact OPT, one core, from zero,
alternating, median of 3; selections saved for the SF1 measurement."""
import argparse
import copy, json, os, sys, time
from fractions import Fraction
from pathlib import Path
from statistics import median

parser = argparse.ArgumentParser(description='Time Greedy-1k and solver-free exact OPT on one core.')
parser.add_argument('root', type=Path, help='Output of the in-memory selection pipeline')
parser.add_argument('output', type=Path)
parser.add_argument('cpu', type=int)
parser.add_argument('--workload', choices=('bi', 'lsqb'), default='lsqb')
args = parser.parse_args()
root, out, cpu = args.root, args.output, args.cpu
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from selection.optimizer import _Problem, optimize_lean, evaluate
import selection.exact as ex
import opt_lag
assert os.sched_getaffinity(0) == {cpu}
out.mkdir(parents=True, exist_ok=True)
summary = json.loads((root / 'summary.json').read_text())
result = dict(cpu=cpu, repeats=3, cases={})
for mb in {'bi': (4, 8, 16, 32, 64), 'lsqb': (1, 2, 4, 8, 16)}[args.workload]:
    b = mb * 1_000_000
    model = json.loads((root / 'problems' / f'{b}.json').read_text())
    model['budget_bytes'] = b
    samples = []
    for repeat in range(1, 4):
        cur = copy.deepcopy(model)
        t = time.monotonic(); g = optimize_lean(cur, max_heuristic_evaluations=1000); gt = time.monotonic() - t
        cur = copy.deepcopy(model)
        t = time.monotonic()
        d = _Problem(cur); red, _ = ex._reduce_plan_choices(d); r = opt_lag.solve(d, red)
        ot = time.monotonic() - t
        assert not d.violations(r['mask'])
        assert d.objective(r['mask']) >= Fraction(g['objective']), 'OPT below Greedy'
        samples.append(dict(greedy_seconds=gt, opt_seconds=ot))
    selected = sorted(d.ids[i] for i in range(d.n) if r['mask'] >> i & 1)
    opt_eval = evaluate(copy.deepcopy(model), selected)
    for name, res in (('select-greedy1k', g), ('select-opt', opt_eval)):
        target = root / name / str(b)
        target.mkdir(parents=True, exist_ok=True)
        (target / 'selection.json').write_text(json.dumps(res, indent=2, default=str) + '\n')
    base = sum(Fraction(q['frequency']) * Fraction(str(q['baseline_cost'])) for q in model['queries'])
    case = dict(median_greedy_seconds=median(s['greedy_seconds'] for s in samples),
                median_opt_seconds=median(s['opt_seconds'] for s in samples), samples=samples,
                greedy_objective=str(g['objective']), opt_objective=str(opt_eval['objective']),
                greedy_over_opt=float(Fraction(g['objective']) / Fraction(opt_eval['objective'])),
                model_speedup=dict(greedy=float(base / (base - Fraction(g['objective']))),
                                   opt=float(base / (base - Fraction(opt_eval['objective'])))),
                indexes=dict(greedy=len(g['selected']), opt=len(selected)),
                size_mb=dict(greedy=int(g['size_bytes']) / 1e6, opt=int(opt_eval['size_bytes']) / 1e6))
    result['cases'][f'{mb}mb'] = case
    (out / 'results.json').write_text(json.dumps(result, indent=2))
    print(json.dumps(dict(budget_mb=mb, greedy_s=case['median_greedy_seconds'], opt_s=case['median_opt_seconds'],
                          ratio=case['greedy_over_opt'])), flush=True)
result['complete'] = True
(out / 'results.json').write_text(json.dumps(result, indent=2))
