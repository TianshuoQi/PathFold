#!/usr/bin/env python3
"""Measure one complete Neo4j BI baseline batch in an independent copy."""
from __future__ import annotations

import argparse
import csv
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import support as s


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dataset', choices=('bi-sf10',), default='bi-sf10')
    parser.add_argument('--root-dir', type=Path, required=True)
    parser.add_argument('--run-id', required=True)
    parser.add_argument('--source-database', type=Path, required=True)
    parser.add_argument('--neo4j-home', type=Path, required=True)
    parser.add_argument('--java-home', type=Path, required=True)
    parser.add_argument('--plugin-dir', type=Path, required=True)
    parser.add_argument('--timeout', type=int, default=7200)
    parser.add_argument('--heap', default='160G')
    parser.add_argument('--pagecache', default='32G')
    parser.add_argument('--tx-memory', default='160G')
    args = parser.parse_args()
    if not args.run_id or '/' in args.run_id or args.run_id in ('.', '..'):
        parser.error('--run-id must be one directory name')
    root = args.root_dir.resolve()
    run_root = root / 'experiments/exp1/part2/neo4j/bi-sf10/runs'
    run = run_root / args.run_id
    source = args.source_database.resolve()
    database = run / 'databases/baseline'
    if run.exists():
        raise FileExistsError(run)
    run.mkdir(parents=True)
    s.exp1.copy_database(source, database)
    temp = run / 'tmp'
    temp.mkdir()
    for key in ('TMPDIR', 'TMP', 'TEMP'):
        os.environ[key] = str(temp)
    os.environ['JAVA_TOOL_OPTIONS'] = '-Djava.io.tmpdir=' + str(temp)

    files = s.exp1.snapshot('neo4j')
    archive = run / 'query-sources'
    archive.mkdir()
    for item in files.values():
        (archive / (item['sha256'] + '.cypher')).write_text(item['text'])
    (run / 'queries.json').write_text(json.dumps(files, indent=2) + '\n')
    (run / 'runner.py').write_text(Path(__file__).read_text())
    parameters = s.ROOT / f'parameters/{args.dataset}/experiment-benchmark.csv'
    parameter_hash = s.digest(parameters)
    rows = s.exp1.collect_parameters(args.dataset, s.QUERIES)
    s.all_cases(args.dataset)
    with (run / 'parameters.csv').open('w', newline='') as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]), delimiter='|')
        writer.writeheader()
        writer.writerows(rows)
    metadata = {
        'dataset': args.dataset, 'system': 'neo4j', 'queries': list(s.QUERIES),
        'measured_queries': list(s.QUERIES), 'cases': 10,
        'warmups': 1, 'repetitions': 3, 'schedule': 'parameter-major-build-once',
        'parameter_source': str(parameters), 'parameter_source_sha256': parameter_hash,
        'purpose': 'formal-exp1',
        'formal_comparison_eligible': True,
        'root_dir': str(root), 'source_database': str(source),
        'database': str(database), 'command': sys.argv,
    }
    (run / 'run.json').write_text(json.dumps(metadata, indent=2) + '\n')
    measure_args = SimpleNamespace(dataset=args.dataset, cases=10, warmups=1,
                                   repetitions=3, measure_queries=())
    engine_args = SimpleNamespace(root_dir=root, dataset=args.dataset, timeout=args.timeout,
                                  kuzu_threads=8, neo4j_home=args.neo4j_home.resolve(),
                                  java_home=args.java_home.resolve(),
                                  plugin_dir=[args.plugin_dir.resolve()])
    config = s.exp1.config_for(engine_args, 'neo4j')
    config['neo4j_memory'] = (args.heap, args.pagecache, args.tx_memory)
    config['databases']['neo4j']['bi_baseline'] = str(database)
    output = run / 'baseline'
    output.mkdir()
    with s.common.Engine('neo4j', 'bi', 'baseline', config, output) as engine:
        _, nodes = engine.execute('MATCH(n) RETURN count(n)', {}, timed=False)
        _, edges = engine.execute('MATCH()-[r]->() RETURN count(r)', {}, timed=False)
        if [nodes[0][0], edges[0][0]] != s.exp1.COUNTS[args.dataset]:
            raise RuntimeError(f'{args.dataset} source graph cardinality differs')
        engine.runtime['dataset_counts'] = s.exp1.COUNTS[args.dataset]
        if s.digest(parameters) != parameter_hash:
            raise RuntimeError('authoritative parameter CSV changed before timing')
        s.exp1.measure(engine, measure_args, rows, files, output)
    samples, identity = s.load_reference(run, list(s.QUERIES),
                                         s.all_cases(args.dataset), args.dataset)
    acceptance = {'status': 'PASS', 'dataset': args.dataset,
                  'purpose': metadata['purpose'], 'samples': len(samples),
                  'queries': list(s.QUERIES), 'parameter_groups': 10,
                  'baseline_identity': identity,
                  'formal_sf10_eligible': True}
    (run / 'acceptance.json').write_text(json.dumps(acceptance, indent=2) + '\n')
    print(json.dumps({'status': 'PASS', 'run': str(run), 'samples': len(samples)}), flush=True)


if __name__ == '__main__':
    main()
