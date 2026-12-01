"""Shared validated five-sample query timing summary."""
from fractions import Fraction as F
import statistics
from myscripts.measure_index_runtime import stable_signature

def summary(raw):
    if not raw.get('ok'):
        raise ValueError('Query failed: ' + str(raw.get('error')))
    signature = stable_signature(raw)
    timed = [F(str(s['elapsed_ms'])) / 1000 for s in raw['samples'] if s['phase'] == 'timed']
    if len(timed) != 5 or sum(s['phase'] == 'warmup' for s in raw['samples']) != 1:
        raise ValueError('Expected exactly one warmup and five timed samples')
    return {'signature': list(signature), 'seconds': str(statistics.median(timed)),
            'min_seconds': str(min(timed)), 'max_seconds': str(max(timed))}
