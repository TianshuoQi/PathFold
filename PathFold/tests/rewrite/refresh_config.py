#!/usr/bin/env python3
"""Rebuild the pinned inputs of check_rewrite_correctness from the experiment package.

The cases (ids and SF1 parameters) stay as they are. Each case's NeuG and
Neo4j baseline query, its NeuG rewrite targets and each workload's NeuG index
setup are taken from experiments/exp-1/manifest.json, so the check runs the
queries and indexes of the experiments. Regenerate the Neo4j references with
neo4j_references.py afterwards; run.py refuses references that no longer
match the inputs.

  python3 tests/rewrite/refresh_config.py --docs /path/to/document
"""
import argparse
import hashlib
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
INPUTS = HERE / 'inputs'
HELPERS = ('run_workload.py', 'render_bi_node_indexes.py')


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write(path, value):
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + '\n')


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--docs', type=Path, required=True, help='experiment package checkout')
    docs = parser.parse_args().docs.resolve()
    manifest = json.loads((docs / 'experiments/exp-1/manifest.json').read_text())
    engines = {(q['workload'], q['query'].upper()): q['engines'] for q in manifest['queries']}
    config = json.loads((INPUTS / 'config.json').read_text())
    for case in config['cases']:
        entry = engines[(case['workload'], case['query'].upper())]
        for engine, source, text in (('neug', 'neug_source', 'neug_template'),
                                     ('neo4j', 'neo4j_source', 'neo4j_query')):
            case[source] = entry[engine]['baseline']['path']
            case[text] = (docs / case[source]).read_text()
        if entry['neug'].get('rewrite_targets'):
            case['rewrite_targets'] = entry['neug']['rewrite_targets']
        else:
            case.pop('rewrite_targets', None)
    config['setup'] = {
        workload: [{'path': item['path'], 'sql': (docs / item['path']).read_text()}
                   for item in manifest['setup']['neug'][workload]]
        for workload in sorted({case['workload'] for case in config['cases']})}
    write(INPUTS / 'config.json', config)
    write(INPUTS / 'helpers.json',
          {name: sha256(docs / 'NeuG/scripts/benchmark' / name) for name in HELPERS})
    parameter_index = json.loads((INPUTS / 'parameter-index.json').read_text())
    parameter_index['sha256'] = sha256(docs / parameter_index['path'])
    write(INPUTS / 'parameter-index.json', parameter_index)
    print(f"{len(config['cases'])} cases, setup: "
          + ', '.join(f'{w} {len(s)}' for w, s in config['setup'].items()))


if __name__ == '__main__':
    main()
