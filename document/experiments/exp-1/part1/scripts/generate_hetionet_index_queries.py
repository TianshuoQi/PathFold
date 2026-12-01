#!/usr/bin/env python3
"""Regenerate Neo4j+/Kuzu+ Hetionet optimized queries from their baselines.

Optimized = baseline with the indexed prefix (hops up to the key node) replaced
by a read of the key node's count property. The remaining hops keep the
baseline's labels, undirected edges and one-MATCH-per-hop shape. No HINT, no
edge direction, no pre-aggregation, no degree tricks.

The key node keeps only rows with a positive stored count (`WHERE key.prop > 0`):
the baseline join produces a key node only if at least one prefix path reaches
it, so this is the existence condition of the replaced prefix, not an extra
filter. It changes no result (a zero count adds nothing to the sum).

usage: experiments/exp-1/part1/scripts/generate_hetionet_index_queries.py [--write]
"""
import re
import sys
from pathlib import Path

HOP = re.compile(r'MATCH\s*\((\w+)(?::(\w+))?\)\s*-\[:(\w+)\]-\s*\((\w+)(?::(\w+))?\)')
SUM = re.compile(r'sum\(\s*(\w+)\.(het_\w+)')


def hops(text):
    out, labels = [], {}
    for a, la, rel, b, lb in HOP.findall(text):
        labels.setdefault(a, la)
        labels.setdefault(b, lb)
        out.append((a, rel, b))
    return out, labels


def generate(baseline, optimized, name):
    seq, labels = hops(baseline)
    m = SUM.search(optimized)
    if not m:
        raise ValueError(f'{name}: no index read')
    key, prop = m.groups()
    end = next(i for i, (_, _, b) in enumerate(seq) if b == key)
    rest = seq[end + 1:]
    if not rest:
        raise ValueError(f'{name}: nothing left after key {key}')
    lines = [f'// {name}: baseline hops after `{key}` + read of {key}.{prop}.',
             '// Same labels, undirected edges and one hop per clause, as in the baseline;',
             '// WHERE keeps the key nodes that the replaced prefix reaches (count > 0).']
    seen = {key}
    for i, (a, rel, b) in enumerate(rest):
        # The first remaining hop starts at the key node, which carries the
        # label written in the replaced prefix; later hops start at a node
        # already bound with its label.
        la = f'{a}:{labels[a]}' if i == 0 or a not in seen else a
        lb = f'{b}:{labels[b]}'
        lines.append(f'MATCH ({la})-[:{rel}]-({lb})')
        if i == 0:
            lines.append(f'WHERE {key}.{prop} > 0')
        seen |= {a, b}
    lines.append(f'RETURN coalesce(sum({key}.{prop}), 0) AS count')
    return '\n'.join(lines) + '\n'


def main():
    root = Path(__file__).resolve().parents[4]
    write = '--write' in sys.argv
    for system in ('Neo4j', 'Kuzu'):
        for opt in sorted((root / system / 'queries/optimized/hetionet').glob('*.cypher')):
            base = root / system / 'queries/baseline/hetionet' / opt.name
            new = generate(base.read_text(), opt.read_text(), opt.stem)
            if write:
                opt.write_text(new)
            print(f'== {system} {opt.stem}\n{new}')


if __name__ == '__main__':
    main()
