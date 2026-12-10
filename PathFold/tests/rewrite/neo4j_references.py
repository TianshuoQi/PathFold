#!/usr/bin/env python3
"""Write the Neo4j reference rows of the check_rewrite_correctness cases.

Runs each case's Neo4j baseline query (config.json neo4j_query) with its SF1
parameters on a Neo4j server that holds the same SF1 dataset as the NeuG
database of that workload, and writes reference/references/<case>-neo4j.json
and both reference manifests. Pass one Bolt URI per workload; cases of other
workloads keep their references.

  python3 tests/rewrite/neo4j_references.py --docs /path/to/document \\
      --uri bi=bolt://127.0.0.1:7687 lsqb=bolt://127.0.0.1:7688 ...
"""
import argparse
import hashlib
import json
import os
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent


def write(path, value):
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + '\n')


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--docs', type=Path, required=True, help='experiment package checkout')
    parser.add_argument('--uri', nargs='+', required=True, metavar='WORKLOAD=URI')
    parser.add_argument('--case', nargs='+', help='only these case ids')
    args = parser.parse_args()
    uris = dict(item.split('=', 1) for item in args.uri)
    os.environ['REWRITE_DOCS'] = str(args.docs.resolve())
    sys.path.insert(0, str(HERE))
    from common import CONFIG, canonical, parameters
    import neo4j

    references = HERE / 'reference/references'
    for workload, uri in uris.items():
        cases = [c for c in CONFIG['cases'] if c['workload'] == workload
                 and (not args.case or c['id'] in args.case)]
        if not cases:
            raise SystemExit(f'no cases for workload {workload}')
        with neo4j.GraphDatabase.driver(uri, auth=None, notifications_min_severity='OFF') as driver:
            for case in cases:
                with driver.session() as session:
                    start = time.perf_counter()
                    rows = [list(record.values()) for record in
                            session.run(case['neo4j_query'], parameters(case, 'neo4j'))]
                    seconds = time.perf_counter() - start
                write(references / f"{case['id']}-neo4j.json", dict(
                    status='ok', workload=workload, query=case['query'],
                    parameters=case['parameters'], rows=canonical(rows), seconds=seconds))
                print(f"{case['id']}: {len(rows)} rows, {seconds:.2f} s", flush=True)
    files = {path.name: hashlib.sha256(path.read_bytes()).hexdigest()
             for path in sorted(references.glob('*-neo4j.json'))}
    stale = sorted(set(files) - {c['id'] + '-neo4j.json' for c in CONFIG['cases']})
    if stale:
        raise SystemExit(f'references without a case: {stale}')
    for manifest in (HERE / 'inputs/neo4j-reference-manifest.json',
                     HERE / 'reference/neo4j-reference-manifest.json'):
        value = json.loads(manifest.read_text())
        value['files'] = files
        write(manifest, value)


if __name__ == '__main__':
    main()
