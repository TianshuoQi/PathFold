#!/usr/bin/env python3
"""Summarize one uniform NeuG Exp6 run without adopting historical samples."""
from __future__ import annotations

import argparse
import csv
import json
import math
from pathlib import Path
import statistics
import sys

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / 'experiments/_shared/scripts/benchmark'))
sys.path.insert(0, str(ROOT / 'experiments/exp-2/scripts'))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import run_query_speedup as common
from summarize_neug_index_build_run import statement_kind

SCALES = ('sf1', 'sf3', 'sf10', 'sf30')
QUERIES = tuple(q for q in range(1,21) if q not in (1,7,18))


def csvwrite(path, fields, records):
    with path.open('w', newline='') as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, lineterminator='\n')
        writer.writeheader()
        writer.writerows(records)


def collect(root, run_id):
    points, samples, costs, provenance = {}, [], [], []
    identities = set()
    for scale in SCALES:
        run = root/f'bi-{scale}/runs'/run_id
        progress = run/'progress.json'
        if not progress.exists() or json.loads(progress.read_text()).get('stage') != 'completed':
            continue
        metadata = json.loads((run/'run.json').read_text())
        if (metadata['queries'] != list(QUERIES) or
            (metadata['cases'],metadata['warmups'],metadata['repetitions']) != (10,1,3) or
            any(v != dict(cases=10,warmups=1,repetitions=3) for v in metadata['query_protocol'].values())):
            raise ValueError(f'{scale}: protocol mismatch')
        identity = metadata['identity']
        identities.add((identity['engine_commit'], identity['engine_dirty_diff_sha256'],identity['library_sha256']))
        with (run/'parameters.csv').open() as handle:
            parameters = {(r['query'].upper().replace('BI-','BI'),int(r['sample_index'])):json.loads(r['parameters'])
                          for r in csv.DictReader(handle,delimiter='|')}
        rows = [json.loads(x) for x in (run/'optimized/samples.jsonl').read_text().splitlines()]
        expected = {(f'BI{q}',p,phase,i) for q in QUERIES for p in range(1,11)
                    for phase,n in [('warmup',1),('performance',3)] for i in range(1,n+1)}
        keys = [(r['query'],r['parameter'],r['phase'],r['iteration']) for r in rows]
        if len(keys) != len(set(keys)) or set(keys) != expected:
            raise ValueError(f'{scale}: missing or duplicate samples')
        for r in rows:
            if not math.isfinite(r['seconds']) or r['seconds'] <= 0 or r['parameters'] != parameters[r['query'],r['parameter']]:
                raise ValueError(f'{scale}: invalid sample or parameter mismatch')
            samples.append(dict(scale=scale,query=r['query'],parameter=r['parameter'],phase=r['phase'],
                                iteration=r['iteration'],seconds=r['seconds'],result_rows=len(r['rows'])))
        for q in QUERIES:
            group_means = []
            for p in range(1,11):
                group = [r for r in rows if r['query']==f'BI{q}' and r['parameter']==p]
                if any(not common.equal(group[0]['rows'],r['rows']) for r in group[1:]):
                    raise ValueError(f'{scale}/BI{q}/{p}: inconsistent repetitions')
                formal = [r['seconds'] for r in group if r['phase']=='performance']
                group_means.append(sum(formal)/3)
            points[scale,f'BI{q}'] = sum(group_means)/10
            provenance.append(dict(scale=scale,query=f'BI{q}',source_run=str(run),
                parameter_source=metadata['parameter_source'],parameter_source_sha256=metadata['parameter_source_sha256'],
                engine_commit=identity['engine_commit'],library_sha256=identity['library_sha256'],
                query_threads=metadata['threads'],fill_threads=metadata['setup_threads'],
                parameter_groups=10,warmups=1,repetitions=3,validation='repetition-consistency'))
        statements = run/'optimized/index-build-statements.jsonl'
        if statements.exists():
            for r in map(json.loads,statements.read_text().splitlines()):
                costs.append(dict(scale=scale,**r))
    if len(identities)>1:
        raise ValueError('scales used different runtime builds or source patches')
    return points,samples,costs,provenance


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root',type=Path,required=True)
    parser.add_argument('--run-id',required=True)
    parser.add_argument('--output-dir',type=Path,required=True)
    parser.add_argument('--require-complete',action='store_true')
    args=parser.parse_args()
    points,samples,costs,provenance=collect(args.root,args.run_id)
    args.output_dir.mkdir(parents=True,exist_ok=True)
    records=[dict(query=f'BI{q}',**{s:f'{points[s,f"BI{q}"]:.3f}' if (s,f'BI{q}') in points else '' for s in SCALES})
             for q in QUERIES]
    csvwrite(args.output_dir/'results.csv',['query',*SCALES],records)
    csvwrite(args.output_dir/'samples.csv',['scale','query','parameter','phase','iteration','seconds','result_rows'],samples)
    if provenance:
        csvwrite(args.output_dir/'provenance.csv',list(provenance[0]),provenance)
        query_times=[];cost_rows=[]
        for item in provenance:
            scale,query=item['scale'],item['query']
            query_times.append(dict(item,optimized_seconds=points[scale,query]))
            fills=[r['seconds'] for r in costs if r['scale']==scale and r['query_number']==int(query[2:])
                   and r['status']=='PASS' and statement_kind(r['statement'])=='FILL']
            path=Path(item['source_run'])/'optimized/rewrite-times.jsonl'
            rewrites=[r['elapsed_us']/1e6 for r in map(json.loads,path.read_text().splitlines())
                      if r.get('query')==query and r.get('observed') and r.get('elapsed_us') is not None] if path.exists() else []
            cost_rows.append(dict(scale=scale,query=query,fill_seconds_total=sum(fills) if fills else '',
                fill_calls=len(fills),warmup_v4_rewrite_seconds_mean=statistics.mean(rewrites) if rewrites else '',
                rewrite_records=len(rewrites)))
        csvwrite(args.output_dir/'query-times.csv',list(query_times[0]),query_times)
        csvwrite(args.output_dir/'costs.csv',list(cost_rows[0]),cost_rows)
    with (args.output_dir/'costs.jsonl').open('w') as handle:
        for r in costs:handle.write(json.dumps(r)+'\n')
    missing=[f'{s}/BI{q}' for s in SCALES for q in QUERIES if (s,f'BI{q}') not in points]
    (args.output_dir/'coverage.json').write_text(json.dumps(dict(completed=len(points),expected=68,missing=missing),indent=2)+'\n')
    print(f'Exp6: {len(points)}/68 points; {args.output_dir}')
    if args.require_complete and missing:raise SystemExit('incomplete Exp6 run')


if __name__=='__main__':main()
