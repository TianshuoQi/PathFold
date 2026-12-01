#!/usr/bin/env python3
"""Validate and summarize a completed current-scope NeuG Exp2 run."""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
from pathlib import Path
import re

EXPECTED = {'bi':18, 'lsqb':7, 'finbench':7, 'hetionet':23}


def statement_kind(text):
    # Native records preserve SQL comments. Classify the SQL after leading comments.
    while True:
        match = re.match(r'\A\s*(?://[^\n]*(?:\n|$)|/\*.*?\*/)', text, re.S)
        if match is None:
            break
        text = text[match.end():]
    match = re.match(r'[A-Za-z]+', text.lstrip())
    if match is None:
        raise ValueError('statement has no SQL keyword')
    return match.group().upper()


def read_rows(path):
    with path.open() as handle:
        return list(csv.DictReader(handle))


def csvwrite(path, rows):
    with path.open('w', newline='') as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]), lineterminator='\n')
        writer.writeheader()
        writer.writerows(rows)


def publish(root, output):
    output.mkdir(parents=True, exist_ok=True)
    samples, statements, results, identities, checks = [], [], [], [], {}
    thread_counts = set()
    for workload, expected in EXPECTED.items():
        directory = root/workload
        metadata = json.loads((directory/'run.json').read_text())
        threads = metadata['threads']
        thread_counts.add(threads)
        acceptance = json.loads((directory/'acceptance.json').read_text())
        rows = read_rows(directory/'construction.csv')
        if acceptance['status'] != 'PASS' or len(rows) != expected or acceptance['completed'] != expected:
            raise ValueError(f'incomplete {workload} setup collection')
        if {(r['source'], bool(r['parameter'])) for r in rows} != {
                (r['path'],r['parameterized']) for r in metadata['tasks']}:
            raise ValueError(f'{workload}: executed sources differ from the declared plan')
        identities.append(metadata['identity'])
        checks[workload] = dict(acceptance=acceptance,
            input=json.loads((directory/'input-check.json').read_text()),source_run=str(directory))
        path = directory/('optimized/index-build-statements.jsonl' if workload=='bi' else 'statements.jsonl')
        raw_statements = [json.loads(line) for line in path.read_text().splitlines()]
        for row in rows:
            seconds = float(row['build_seconds'])
            if row['status'] != 'PASS' or not math.isfinite(seconds) or seconds <= 0:
                raise ValueError('invalid construction sample')
            source = metadata['sources'][row['source']]
            if hashlib.sha256(source['text'].encode()).hexdigest() != row['source_sha256']:
                raise ValueError('source snapshot hash mismatch')
            phase = 'parameter-build' if row['parameter'] else 'static-build'
            selected = [r for r in raw_statements if r['source']==row['source']]
            kinds = []
            for index, statement in enumerate(selected, 1):
                if (statement['status'] != 'PASS' or not math.isfinite(statement['seconds'])
                        or statement['seconds'] <= 0):
                    raise ValueError('failed or invalid statement sample')
                kind = statement_kind(statement['statement'])
                kinds.append(kind)
                statements.append(dict(workload=workload,query=row['query'],phase=phase,
                    source=row['source'],parameter=row['parameter'],statement_index=index,
                    statement_kind=kind,recorded_statement_kind=statement['statement_kind'],
                    seconds=statement['seconds'],threads=threads,status='PASS',
                    statement_sha256=hashlib.sha256(statement['statement'].encode()).hexdigest(),
                    statement=statement['statement']))
            sample = dict(row,phase=phase)
            samples.append(sample)
            scope = ('shared-dependency-only' if not selected else
                     'ddl-only' if 'FILL' not in kinds else 'complete-setup')
            fill_seconds = sum(r['seconds'] for r,k in zip(selected,kinds) if k=='FILL')
            results.append(dict(workload=workload,query=row['query'],phase=phase,parameter=row['parameter'],
                build_seconds=f'{seconds:.3f}' if selected else '',
                fill_seconds=f'{fill_seconds:.3f}' if 'FILL' in kinds else '',
                statements=len(selected),fill_calls=kinds.count('FILL'),threads=threads,
                status='SHARED' if not selected else 'PASS',scope=scope,
                source=row['source'],shared_queries=row['shared_queries']))
    keys = {(i['engine_commit'],i['engine_dirty_diff_sha256'],i['library_sha256']) for i in identities}
    if len(thread_counts) != 1:
        raise ValueError('workloads used different FILL thread counts')
    if len(keys)!=1:
        raise ValueError('workloads used different runtime builds')
    csvwrite(output/'construction.csv',samples)
    csvwrite(output/'statements.csv',statements)
    csvwrite(output/'results.csv',results)
    mappings = json.loads((root/'query-index-map.json').read_text())
    for entry in mappings['bi']:
        for key in ('index','parameter_index'):
            entry[key] = [p if p.startswith('NeuG/queries/') else 'NeuG/queries/'+p for p in entry[key]]
    (output/'query-index-map.json').write_text(json.dumps(mappings,indent=2)+'\n')
    (output/'validation.json').write_text(json.dumps(dict(status='PASS',setups=55,
        statements=len(statements),fill_calls=sum(r['statement_kind']=='FILL' for r in statements),
        workloads=checks),indent=2)+'\n')
    (output/'run.json').write_text(json.dumps(dict(experiment='Exp-2',identity=identities[0],
        query_threads=None,fill_threads=threads,setup_samples=1,parameter_group=1,
        parameter_source='parameters/bi-sf10/experiment-benchmark.csv',
        parameter_source_sha256=next(value for key,value in
            json.loads((root.parent/'inputs/hashes.json').read_text()).items()
            if key.endswith('/parameters/bi-sf10/experiment-benchmark.csv')),
        scope=EXPECTED,raw_root=str(root),
        timing='complete setup including DDL/reset/FILL and full result consumption; copy/open/close/checkpoint excluded',
        shared_costs='BI10 executes no new statements because its countryName definition is already built by BI3; its displayed independent build cost is blank',
        statement_classification='leading comments ignored for kind; original kind and SQL retained',
        storage_measurement='not part of this run'),indent=2)+'\n')
    return len(samples),len(statements)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root',type=Path,required=True)
    parser.add_argument('--output-dir',type=Path,required=True)
    args=parser.parse_args()
    samples,statements=publish(args.root,args.output_dir)
    print(f'Exp2: {samples} completed setup records, {statements} statement samples; {args.output_dir}')


if __name__=='__main__':main()
