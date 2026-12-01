"""Greedy-1k vs OPT on labserver, one core, from zero: from the priced model in
memory to a selection. Greedy-1k = the whole optimize_lean call. OPT = the whole
solve_exact call (problem build, plan reduction, model build, primary solve,
strictly-better infeasibility proof, storage tiebreak); phase boundaries are
timestamped without removing any step."""
import copy, hashlib, inspect, json, os, sys, time
from datetime import datetime, timezone
from fractions import Fraction
from pathlib import Path
from statistics import median

from ortools.sat.python import cp_model  # imported before any timer
import selection.exact as exact_module
import selection.optimizer as greedy_module

output, data, cpu = Path(sys.argv[1]), Path(sys.argv[2]), int(sys.argv[3])
assert os.sched_getaffinity(0) == {cpu}


def read(path):
    return json.loads(path.read_text())


def checkpoint(result):
    path = output / 'results.json'
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps(result, indent=2) + '\n')
    temp.replace(path)


def log(stage, **fields):
    print(json.dumps(dict(stage=stage, utc=datetime.now(timezone.utc).isoformat(), **fields)), flush=True)


def instrument_opt():
    source = inspect.getsource(exact_module._solve_exact)
    marks = [
        ('    model = cp_model.CpModel()\n', 'built'),
        ("    else:\n        engine = solver()\n        status = engine.solve(model)\n", None),
        ('    contradiction = unoptimized.clone()\n', 'primary'),
        ('    if not large_objective:\n        model.add(objective == optimum)\n', 'proof'),
        ('    selected = [cid for cid, variable in zip(data.ids, x) if engine.value(variable)]\n', 'tiebreak'),
        ('    result = _result(data, mask, optimum_value', 'checked'),
    ]
    for marker, _ in marks:
        assert source.count(marker) == 1, marker
    source = source.replace('    started = time.monotonic()\n',
                            '    started = time.monotonic()\n    _marks = [(\'start\', started)]\n')
    for marker, name in marks:
        if name is None:
            source = source.replace(marker, marker.replace(
                "        status = engine.solve(model)\n",
                "        _marks.append(('model', time.monotonic()))\n        status = engine.solve(model)\n"))
        else:
            source = source.replace(marker, f"    _marks.append(('{name}', time.monotonic()))\n" + marker)
    source = source.replace("    result = _result(data, mask, optimum_value",
                            "    stats['phase_marks'] = _marks\n    result = _result(data, mask, optimum_value")
    exec(compile(source, exact_module.__file__, 'exec'), exact_module.__dict__)


def phases(marks):
    names = [n for n, _ in marks]
    times = dict(marks)
    spans = {}
    for a, b, label in (('start', 'built', 'build_and_reduce'), ('built', 'model', 'model_build'),
                        ('model', 'primary', 'primary_solve'), ('primary', 'proof', 'optimality_proof'),
                        ('proof', 'tiebreak', 'storage_tiebreak'), ('tiebreak', 'checked', 'final_check')):
        if a in times and b in times:
            spans[label] = times[b] - times[a]
    return spans


instrument_opt()
summary = {'complete': False, 'host': os.uname().nodename, 'cpu': cpu, 'workers': 1, 'hint': 'none', 'repeats': 3,
           'protocol': 'from zero on one core; Greedy-1k = optimize_lean; OPT = full solve_exact '
                       '(incl. optimality proof and storage tiebreak)', 'cases': {}}
checkpoint(summary)
campaigns = [('lsqb', data / 'lab-lsqb', (1, 2, 4, 8, 16)),
             ('bi', data / 'lab-bi256', (4, 8, 16, 32, 64))]
for dataset, original, budgets in campaigns:
    for mb in budgets:
        case = f'{dataset}-{mb}mb'
        budget = mb * 1_000_000
        priced = original / 'problems' / f'{budget}.json'
        model = read(priced)
        archived = {}
        for name, sub in (('opt', 'select-opt-1thread/{}/plan-exact'), ('greedy', 'select-greedy-1k/{}/plan-approx')):
            path = original / sub.format(budget) / 'selection.json'
            if path.exists():
                archived[name] = Fraction(read(path)['objective'])
        result = {'model': str(priced), 'model_sha256': hashlib.sha256(priced.read_bytes()).hexdigest(),
                  'archived_objectives_checked': sorted(archived), 'samples': []}
        summary['cases'][case] = result
        for repeat in range(1, 4):
            current = copy.deepcopy(model); current['budget_bytes'] = budget
            w, c = time.monotonic(), time.process_time()
            greedy = greedy_module.optimize_lean(current, max_heuristic_evaluations=1000)
            greedy_wall, greedy_cpu = time.monotonic() - w, time.process_time() - c
            current = copy.deepcopy(model); current['budget_bytes'] = budget
            w, c = time.monotonic(), time.process_time()
            exact = exact_module.solve_exact(current, workers=1, time_limit=3600, hint=())
            opt_wall, opt_cpu = time.monotonic() - w, time.process_time() - c
            stats = exact['statistics']
            assert stats['status'] == 'OPTIMAL' and stats['strict_improvement_status'] == 'INFEASIBLE'
            g, o = Fraction(greedy['objective']), Fraction(exact['objective'])
            assert g <= o, (case, 'Greedy above the optimum')
            if 'greedy' in archived: assert g == archived['greedy'], (case, 'Greedy')
            if 'opt' in archived: assert o == archived['opt'], (case, 'OPT')
            sample = {'repeat': repeat, 'greedy_wall_seconds': greedy_wall, 'greedy_cpu_seconds': greedy_cpu,
                      'opt_wall_seconds': opt_wall, 'opt_cpu_seconds': opt_cpu,
                      'opt_phases': phases(stats['phase_marks']),
                      'storage_tiebreak_status': stats.get('storage_tiebreak_status'),
                      'greedy_objective': str(g), 'opt_objective': str(o), 'greedy_over_opt': float(g / o) if o else None,
                      'greedy_selected': len(greedy['selected']), 'opt_selected': len(exact['selected'])}
            result['samples'].append(sample)
            checkpoint(summary)
            log('sample', case=case, **{k: v for k, v in sample.items() if k != 'opt_phases'},
                **{k: round(v, 3) for k, v in sample['opt_phases'].items()})
        for field in ('greedy_wall_seconds', 'opt_wall_seconds', 'greedy_cpu_seconds', 'opt_cpu_seconds'):
            result[f'median_{field}'] = median(s[field] for s in result['samples'])
        for phase in result['samples'][0]['opt_phases']:
            result[f'median_opt_{phase}_seconds'] = median(s['opt_phases'][phase] for s in result['samples'])
        checkpoint(summary)
        log('case_done', case=case, greedy_s=result['median_greedy_wall_seconds'], opt_s=result['median_opt_wall_seconds'])
summary['complete'] = True
checkpoint(summary)
log('complete')
