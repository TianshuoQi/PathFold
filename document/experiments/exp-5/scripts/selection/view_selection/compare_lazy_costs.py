"""Compare an on-demand priced model with the original priced model."""
import json, sys
lazy, original = (json.load(open(p)) for p in sys.argv[1:3])
orig = {q['id']: q for q in original['queries']}
diff = checked = base_diff = 0
for q in lazy['queries']:
    o = orig[q['id']]
    base_diff += q['baseline_cost'] != o['baseline_cost']
    oc = {p['id']: p['cost'] for p in o['plans']}
    for p in q['plans']:
        checked += 1
        diff += p['cost'] != oc[p['id']]
    assert {p['id'] for p in q['plans']} | {p['id'] for p in q.get('unpriced_plans', [])} == set(oc)
print(json.dumps(dict(plans_checked=checked, plan_cost_differences=diff,
                      baselines_checked=len(lazy['queries']), baseline_differences=base_diff)))
sys.exit(1 if diff or base_diff else 0)
