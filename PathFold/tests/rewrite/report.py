import csv, json, os, pathlib, statistics

def summarize(run, name, cases, correctness_only):
    rows = []
    for case in cases:
        key = case['id']; prefix = name + '-' + key
        verified = json.loads((run/'results'/(prefix+'-plans.json')).read_text())
        log = (run/'logs'/(prefix+'-plans-True.stderr')).read_text()
        hits = [s for s in log.splitlines() if any(m in s for m in ['Successfully applied', 'FILL rollup', 'Inlined deterministic FILL'])]
        if not hits:
            raise RuntimeError(f'{key}: no evidence of automatic rewriting')
        if case['query'] == 'BI13' and 'bi13MessageCount' not in log:
            raise RuntimeError(f'{key}: the message-count parameter index was not hit')
        row = dict(case_id=key, workload=case['workload'], query=case['query'], parameters=case['parameters'],
                   correct=True, rewrite=True, rows=len(verified['True']['rows']), deferred=case['query']=='BI11', rewrite_hits=hits)
        if not correctness_only:
            timed = json.loads((run/'results'/(prefix+'-timing.json')).read_text())
            off = timed['timings']['False']; on = timed['timings']['True']; size = timed['round_size']
            ratios = [statistics.median(off[i:i+size])/statistics.median(on[i:i+size]) for i in range(0,len(off),size)]
            wins = sum(a>b for a,b in zip(off,on))/len(off)
            row.update(index_setup_seconds=timed['setup_seconds'], cold_baseline_ms=timed['False']['cold_ms'], cold_rewrite_ms=timed['True']['cold_ms'], baseline_ms=statistics.median(off), rewrite_ms=statistics.median(on),
                       speedup=statistics.median(off)/statistics.median(on), round_speedups=ratios, paired_win_fraction=wins,
                       stable=min(ratios)>=1.05 and wins>=0.8, pairs=len(off), batch=timed['batch'],batch_policy=timed.get('batch_policy','faster_side_50ms_or_5ms'))
        rows.append(row)
    queries = []
    for workload, query in dict.fromkeys((c['workload'],c['query']) for c in cases):
        selected = [r for r in rows if r['workload']==workload and r['query']==query]
        q = dict(workload=workload,query=query,cases=len(selected),correct=True,rewrite=True,deferred=query=='BI11')
        if not correctness_only:
            q.update(speedup_min=min(r['speedup'] for r in selected),speedup_max=max(r['speedup'] for r in selected),stable=all(r['stable'] for r in selected))
        queries.append(q)
    summary = dict(completed=True, correctness_only=correctness_only, neo4j_rerun=False,
                   neo4j_reference=str(pathlib.Path(os.environ['REWRITE_FIXTURES'])/'references'),cases=rows,queries=queries,numeric_tolerance={'absolute':1e-8,'relative':1e-12,'integers_exact':True,'ordered_rows':True},
                   baseline='Same binary, original queries/parameters and indexed database; only NEUG_DISABLE_INDEX_REWRITE=1/0 differs.',
                   protocol='Single thread on a pinned CPU; at least 2 warm-ups and at least 100 ms; usually 3 rounds of 7 pairs, or 3 rounds of 1 pair when one run exceeds 5 s. Short queries are batched to a 50 ms target estimated from the slower side, with equal counts on both sides. Includes full result materialization; excludes index construction, compilation and result comparison. Stable means >=1.05x in every round, a pairwise win rate >=80%, and all selected parameters of the query passing.')
    (run/'summary.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2)+'\n')
    for filename, data in [('cases.csv',rows),('queries.csv',queries)]:
        keys = [k for k in data[0] if k!='rewrite_hits']
        with (run/filename).open('w',newline='') as out:
            writer=csv.DictWriter(out,fieldnames=keys,extrasaction='ignore');writer.writeheader()
            for row in data:writer.writerow({k:json.dumps(v,ensure_ascii=False) if isinstance(v,(dict,list)) else v for k,v in row.items() if k in keys})
    lines = [f'Finished {len(queries)} queries / {len(rows)} parameter sets',summary['baseline'],summary['protocol'],
             'Correctness is checked against saved Neo4j execution results; Neo4j is not started in this run.',
             'BI/LSQB/FinBench use SF1; Hetionet uses the original graph. The original queries and existing index definitions are unchanged.','']
    for q in queries:
        detail='correct and rewritten' if correctness_only else f"{q['speedup_min']:.3f}--{q['speedup_max']:.3f}x; stable={q['stable']}"
        lines.append(f"{q['workload']} {q['query']}: {detail}"+('; optimization deferred by the user' if q['deferred'] else ''))
    (run/'report.txt').write_text('\n'.join(lines)+'\n')
    unstable=[] if correctness_only else [r['case_id'] for r in rows if not r['stable'] and not r['deferred']]
    print('Report:',run/'report.txt',flush=True)
    if unstable:print('Unstable parameter sets:',', '.join(unstable),flush=True)
    return 3 if unstable else 0
