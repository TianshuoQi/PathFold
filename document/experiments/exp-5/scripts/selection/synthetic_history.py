"""Reproducible synthetic histories for parameter-free query workloads."""
from collections import Counter
from fractions import Fraction
import hashlib
import json
from pathlib import Path
import random


def design_history(queries, *, distribution, total=100000, seed=20261103):
    names = sorted(q['id'] for q in queries)
    if not names or len(set(names)) != len(names):
        raise ValueError('History needs unique query identities')
    if any(q.get('parameter_types') for q in queries):
        raise ValueError('Synthetic history currently requires parameter-free queries')
    if type(total) is not int or total < len(names) or type(seed) is not int:
        raise ValueError('History total must cover every query and seed must be an integer')
    rng = random.Random(seed)
    ranks = names.copy()
    rng.shuffle(ranks)
    hot = []
    if distribution == 'uniform':
        weights = {qid: Fraction(1, len(names)) for qid in names}
    elif distribution == 'hotspot':
        if len(names) < 3:
            raise ValueError('Hotspot history needs at least three queries')
        hot = ranks[:2]
        weights = {qid: Fraction(2, 5) if qid in hot else Fraction(1, 5 * (len(names) - 2))
                   for qid in names}
    else:
        raise ValueError('Unknown simulated history distribution')
    counts = {qid: int(total * weights[qid]) for qid in names}
    remaining = total - sum(counts.values())
    for qid in sorted(ranks, key=lambda q: -(total * weights[q] - counts[q]))[:remaining]:
        counts[qid] += 1
    if any(n <= 0 for n in counts.values()):
        raise ValueError('History too small to retain all query templates')
    history = {qid: [{'parameters': {}, 'count': counts[qid]}] for qid in names}
    sequence = [qid for qid in names for _ in range(counts[qid])]
    rng.shuffle(sequence)
    assert dict(Counter(sequence)) == counts
    design = {'synthetic': True, 'distribution': distribution, 'seed': seed,
        'total_requests': total, 'counts': counts, 'hot_queries': hot,
        'frequencies': {q: str(Fraction(n, total)) for q, n in counts.items()},
        'target_weights': {q: str(w) for q, w in weights.items()},
        'allocation': 'largest remainder; ties use seeded query order',
        'query_sha256': {q['id']: hashlib.sha256(q['cypher'].encode()).hexdigest() for q in queries},
        'frequency_design_uses_timings': False, 'observed_traffic': False,
        'arrival_timestamps_or_qps': None,
        'measurement': 'measure each distinct request, then weight its median by history count; no concurrency simulation'}
    return history, design, sequence


def write_history(folder, queries, **options):
    folder = Path(folder)
    history, design, sequence = design_history(queries, **options)
    trace = folder / 'history-trace.jsonl'
    with trace.open('w') as stream:
        for position, qid in enumerate(sequence):
            stream.write(json.dumps({'sequence': position, 'query_id': qid, 'parameters': {}}) + '\n')
    design.update(trace_file=str(trace.resolve()), trace_sha256=hashlib.sha256(trace.read_bytes()).hexdigest())
    (folder / 'history-design.json').write_text(json.dumps(design, indent=2) + '\n')
    return history, design
