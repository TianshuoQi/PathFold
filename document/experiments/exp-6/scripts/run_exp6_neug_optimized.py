#!/usr/bin/env python3
"""Exp6 optimized-only scaling; raw samples and build/rewrite cost evidence."""
import sys
import csv
import hashlib
import json
import math
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "experiments/_shared/scripts/benchmark"))
import time

import run_exp6_neug as flow

QUERIES = flow.ALL_QUERIES


def validate_samples(context):
    path = context.run/'optimized/samples.jsonl'
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    if any(not math.isfinite(r['seconds']) or r['seconds'] <= 0 for r in rows):
        raise ValueError('optimized samples contain invalid durations')
    keys = [(r['query'], r['phase'], r['iteration'], r['parameter']) for r in rows]
    if len(keys) != len(set(keys)) or set(keys) != flow.sample_keys(context.args):
        raise ValueError('optimized sample identities differ from the requested protocol')
    expected_rows = {(int(r['query'][3:]), int(r['sample_index'])): json.loads(r['parameters'])
                     for r in context.rows}
    output = []
    for q in context.args.queries:
        for parameter in range(1, flow.query_protocol(context.args, q)['cases']+1):
            group = [r for r in rows if r['query']==f'BI{q}' and r['parameter']==parameter]
            if any(r['parameters'] != expected_rows[q,parameter] for r in group):
                raise ValueError('sample parameters differ from repository manifest')
            if any(not context.part.common.equal(group[0]['rows'], r['rows']) for r in group[1:]):
                raise ValueError(f'BI{q}/{parameter}: results differ between repetitions')
            timed = [r['seconds'] for r in group if r['phase']=='performance']
            output.append(dict(scale=context.args.scale, query=f'BI{q}', parameter=parameter,
                optimized_seconds=sum(timed)/len(timed), repetitions=len(timed),
                rows=len(group[0]['rows']), validation='repetition-consistency',
                baseline_comparison='not-run', source_run=str(context.run)))
    return output


def run(context):
    args, destination = context.args, context.run
    destination.mkdir(parents=True, exist_ok=False)
    output = destination/'optimized'
    output.mkdir()
    flow.session_environment(context, output)
    record = flow.run_record(context)
    record.update(mode='optimized-only', order=['copy clean input','full index setup','optimized'],
                  correctness_scope='graph counts, sample identity and repetition consistency; no baseline comparison',
                  setup_threads=args.setup_threads, profile_index_costs=args.profile_index_costs,
                  single_connection=args.single_connection, skip_fill_maintainers=args.skip_fill_maintainers)
    record['optimized_only_runner_sha256'] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    flow.write_json(destination/'run.json', record)
    flow.write_json(destination/'queries.json', context.files)
    with (destination/'parameters.csv').open('w', newline='') as handle:
        writer = csv.DictWriter(handle, fieldnames=list(context.rows[0]), delimiter='|')
        writer.writeheader(); writer.writerows(context.rows)
    database = flow.database_root(context)/'optimized'
    database.parent.mkdir()
    if (args.source_db/'neugdb.lock').exists():
        raise RuntimeError('input database must be offline')
    context.part.copy_database(args.source_db, database)
    # Validate and build on the same connection; no intermediate checkpoint.
    flow.progress_hook(context)
    side = flow.NeuGSide(context, database, 'optimized',
                         execution_threads=None if args.single_connection else args.setup_threads)
    try:
        if side.catalog(): raise RuntimeError('Exp6 needs a pristine input without historical indexes')
        counts = [side.execute('MATCH(n) RETURN count(n)', {}, False)[1][0][0],
                  side.execute('MATCH()-[r]->() RETURN count(r)', {}, False)[1][0][0]]
        if counts != flow.expected_counts(args.dataset): raise RuntimeError('input graph size mismatch')
        flow.write_json(destination/'input-check.json', dict(counts=counts, catalog=[]))
    except BaseException:
        side.close()
        raise
    flow.write_json(output/'plan-check-policy.json',dict(independent_diagnostic_copy=False,
        reason='User requested direct full index build and performance measurement'))
    try:
        for q, source in [(q, p) for q, paths in context.static.items() for p in paths]:
            event = dict(query=f'BI{q}', phase='static-build', path=str(source.relative_to(flow.REPO)),
                         setup_threads=args.setup_threads, parameter_values={})
            context.part.common.emit(output/'execution.jsonl',dict(event,event='index-build-start'))
            started=time.perf_counter()
            side.setup(context.files[str(source.relative_to(flow.REPO))])
            item=dict(event,seconds=time.perf_counter()-started,status='PASS')
            context.part.common.emit(output/'setup.jsonl',item)
            context.part.common.emit(output/'execution.jsonl',dict(item,event='index-build-finish'))
        catalog=sorted(side.catalog(),key=repr)
        flow.write_json(output/'static-build-catalog.json',catalog)
    except BaseException:
        side.close()
        raise
    if not args.single_connection:
        side.close()
        side = flow.NeuGSide(context, database, 'optimized')
    original = context.part.STATIC['neug']
    try:
        if sorted(side.catalog(),key=repr)!=catalog:
            raise RuntimeError('static catalog changed across checkpoint/reopen')
        context.part.STATIC['neug']=()
        context.part.measure(side,flow.measure_arguments(context),context.rows,context.files,output)
    finally:
        context.part.STATIC['neug']=original
        side.close()
    result=validate_samples(context)
    flow.write_json(destination/'optimized-validation.json',result)
    query_results=[]
    for q in args.queries:
        selected=[r for r in result if r['query']==f'BI{q}']
        query_results.append(dict(scale=args.scale,query=f'BI{q}',
            optimized_seconds=sum(r['optimized_seconds'] for r in selected)/len(selected),
            parameter_groups=len(selected),repetitions=flow.query_protocol(args,q)['repetitions'],
            query_threads=args.threads,validation='repetition-consistency',source_run=str(destination)))
    with (destination/'optimized-query-times.csv').open('w',newline='') as handle:
        writer=csv.DictWriter(handle,fieldnames=list(query_results[0]));writer.writeheader();writer.writerows(query_results)

    with (destination/'optimized-parameter-times.csv').open('w',newline='') as handle:
        writer=csv.DictWriter(handle,fieldnames=list(result[0]),delimiter='|')
        writer.writeheader();writer.writerows(result)
    flow.write_json(destination/'progress.json',dict(stage='completed',mode='optimized-only',
        samples_per_side=len(flow.sample_keys(args)),scale=args.scale))
    print('COMPLETE optimized-only',args.scale,len(result),'parameter groups',flush=True)


def main(argv=None):
    argv=list(sys.argv[1:] if argv is None else argv)
    if '--queries' not in argv and not any(a.startswith('--queries=') for a in argv):
        argv += ['--queries', ','.join(map(str,QUERIES))]
    if '--query-protocol-file' not in argv and not any(a.startswith('--query-protocol-file=') for a in argv):
        argv += ['--query-protocol-file',str(flow.REPO/'experiments/exp-6/query-protocol.json')]
    args=flow.parse_args(argv)
    if args.experiment!='exp-6' or args.stage not in ('plan','optimized'):
        raise ValueError('use --experiment exp-6 and --stage plan or optimized')
    if not set(args.queries)<=set(QUERIES):
        raise ValueError('BI1/BI7/BI18 are unsupported')
    if any(flow.query_protocol(args, q) != dict(cases=10, warmups=1, repetitions=3)
           for q in args.queries):
        raise ValueError('Exp6 requires ten parameter groups, one warmup and three formal repetitions for every query')
    if args.threads!=1 or args.setup_threads!=64 or not args.profile_index_costs:
        raise ValueError('Exp6 protocol requires --threads 1 --setup-threads 64 --profile-index-costs')
    context=flow.build_context(args)
    if args.stage=='plan':
        print(json.dumps(dict(mode='optimized-only',scale=args.scale,queries=args.queries,
            query_protocol=args.query_protocol,samples=len(flow.sample_keys(args)),
            source_db=str(args.source_db),run=str(context.run),parameter_source=str(context.parameter_path),
            expected_counts=flow.expected_counts(args.dataset),fill_threads=64,query_threads=1),indent=2))
    else:
        run(context)


if __name__=='__main__':
    sys.excepthook=sys.__excepthook__
    main()
