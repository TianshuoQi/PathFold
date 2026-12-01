"""LSQB request history drawn like the BI one: every query gets one guaranteed
request; the remaining requests are independent draws from Dirichlet(1)
weights (seed 1); 100,000 requests in total. Writes a new LSQB input copy."""
import copy, json, random, shutil, sys
from collections import Counter
from fractions import Fraction
from pathlib import Path

src, dst = Path(sys.argv[1]), Path(sys.argv[2])
if dst.exists():
    raise SystemExit('fresh destination required')
TOTAL, SEED = 100_000, 1
job = json.loads((src / 'prepare/job.json').read_text())
ids = sorted(q['id'] for q in job['queries'])
rng = random.Random(f'lsqb:{SEED}')
raw = [rng.gammavariate(1.0, 1.0) for _ in ids]
weights = [w / sum(raw) for w in raw]
draws = Counter(rng.choices(ids, weights=weights, k=TOTAL - len(ids)))
counts = {q: 1 + draws[q] for q in ids}
assert sum(counts.values()) == TOTAL
shutil.copytree(src, dst, symlinks=True)
job2 = copy.deepcopy(job)
for q in job2['queries']:
    assert len(q['executions']) == 1
    q['executions'][0]['count'] = counts[q['id']]
(dst / 'prepare/job.json').write_text(json.dumps(job2, indent=2) + '\n')
hist = json.loads((src / 'prepare/history.json').read_text())
for q, rows in hist.items():
    assert len(rows) == 1
    rows[0]['count'] = counts[q]
(dst / 'prepare/history.json').write_text(json.dumps(hist, indent=2) + '\n')
design = dict(synthetic=True, distribution='dirichlet(1) over queries, one guaranteed request each',
              seed=SEED, rng='random.Random("lsqb:1")', total_requests=TOTAL,
              counts=counts, frequencies={q: str(Fraction(c, TOTAL)) for q, c in counts.items()},
              hidden_weights=dict(zip(ids, weights)), same_method_as='bi-sf1-random-s1-1024 (template_allocation)',
              replaces='uniform history of generated-selection-v17-inputs-2026-11-06/lsqb')
(dst / 'prepare/history-design.json').write_text(json.dumps(design, indent=2) + '\n')
print(json.dumps(dict(counts=counts, max_share=max(counts.values()) / TOTAL, min_share=min(counts.values()) / TOTAL)))
