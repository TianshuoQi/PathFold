"""Regenerate the stored Neo4j/Kuzu optimized queries with CICO and compare.

For each file in document/<System>/queries/optimized/<workload>/, a fresh
middleware session registers the NeuG index definitions that the NeuG query of
that name uses, rewrites the baseline query of the same name, and compares the
result with the stored file (comments and whitespace ignored). Six stored
hand variants differ in shape from CICO's reusable output; those variants
must still have an indexed, reusable CICO rewrite.

  python3 CICO/tests/optimized_provenance.py --system neo4j [--output report.json]

Exits 1 if any ordinary file differs, or a hand variant loses its reusable rewrite.
"""
import argparse
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import kuzu_optimized_coverage as C  # noqa: E402
import workloads as W  # noqa: E402

WORKLOADS = ('ldbc-bi', 'lsqb', 'finbench', 'hetionet', 'tpch')
# Index directories of the NeuG Exp-1 selection where it is not the query's own:
# BI19 reads the BI14 reply counts; BI4 and BI12 read ROOT_POST, defined with BI9.
INDEX_KEYS = {('ldbc-bi', 'bi-19'): {'bi14'}, ('ldbc-bi', 'bi-4'): {'bi4', 'bi9'}, ('ldbc-bi', 'bi-12'): {'bi9'}}
HAND_VARIANTS = {
    'neo4j': {('ldbc-bi', 'bi-17'): 'delta', ('finbench', 'tcr-11'): 'id',
              ('tpch', 'q18'): 'quantity'},
    'kuzu': {('finbench', 'tcr-10'): 'id2', ('finbench', 'tcr-11'): 'id',
             ('lsqb', 'q6'): None},
}


def normalized(text):
    return ' '.join(re.sub(r'//[^\n]*', '', text).split()).rstrip(';').strip()


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--system', choices=('neo4j', 'kuzu'), required=True)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    C.SYSTEM = args.system
    rows = []
    for workload in WORKLOADS:
        directory = W.DOCS / C.system_dir() / 'queries/optimized' / workload
        for stored in sorted(directory.glob('*.cypher')):
            name = stored.stem
            baseline = C.baseline_file(workload, name)
            keys = INDEX_KEYS.get((workload, name), {C.index_key(workload, name)})
            with C.new_middleware(workload) as mw:
                C.register_indexes(mw, workload, keys)
                result = mw.execute(Path(baseline).read_text(), parameters=C.query_params(workload, baseline))
            same = result.rewritten and normalized(result.cypher) == normalized(stored.read_text())
            hand_variant = (workload, name) in HAND_VARIANTS[args.system]
            parameter = HAND_VARIANTS[args.system].get((workload, name))
            reusable = (result.rewritten and bool(result.indexes)
                        and (parameter is None or (f'${parameter}' in result.cypher
                                                   and parameter not in result.specialized)))
            if hand_variant and not reusable:
                status = 'DIFFERENT'
            elif same:
                status = 'generated'
            else:
                status = 'reusable_variant' if hand_variant else 'DIFFERENT'
            rows.append(dict(workload=workload, query=name, index_directories=sorted(keys), status=status, reason=result.reason,
                             parameter=parameter if hand_variant else None))
            print(f'{workload}/{name}: {status}', flush=True)
    counts = {s: sum(r['status'] == s for r in rows) for s in ('generated', 'reusable_variant', 'DIFFERENT')}
    print(f'{args.system}: {counts["generated"]} text matches, {counts["reusable_variant"]} reusable variants, '
          f'{counts["DIFFERENT"]} different')
    if args.output:
        args.output.write_text(json.dumps(rows, indent=1) + '\n')
    return 1 if counts['DIFFERENT'] else 0


if __name__ == '__main__':
    sys.exit(main())
