#!/usr/bin/env python3
"""Measure native NeuG rewrite with one warmup and three cache-bypassing samples.

The manifest freezes the current 71 SF1 inputs. The databases are prebuilt,
independent, and opened read-only; index setup and FILL are outside this timer.
"""
from __future__ import annotations

import argparse
import csv
import statistics
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import time

DOCS = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(DOCS / 'experiments/_shared/scripts/benchmark'))
from run_exp3_sf1 import (SUCCESS, TIMER, WORKLOADS, canonical_result,
                          compare_results, has_unrendered_parameters)

BEGIN = re.compile(r'^FINAL_ATTEMPT_BEGIN (\w+)$')
END = re.compile(r'^FINAL_ATTEMPT_END (\w+)$')


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def output_directory(path: Path) -> Path:
    resolved = path.expanduser().resolve(strict=False)
    if DOCS == resolved or DOCS in resolved.parents:
        raise ValueError(f'results must be outside the repository: {resolved}')
    return resolved


def load_frozen_cases(path: Path) -> list[dict]:
    cases = json.loads(path.read_text())['cases']
    seen = set()
    for case in cases:
        key = (case['workload'], case['query'])
        if key in seen or case['workload'] not in WORKLOADS:
            raise ValueError(f'duplicate or unknown query: {key}')
        seen.add(key)
        if not re.fullmatch(r'[A-Za-z0-9_.-]+', case['id']):
            raise ValueError(f'invalid case id: {case["id"]}')
        if not case.get('expected_indexes') or not all(
                re.fullmatch(r'[A-Za-z0-9_.-]+', name) for name in case['expected_indexes']):
            raise ValueError(f'missing intended index names: {key}')
        sql = (path.parent / case['sql_path']).resolve(strict=True)
        if sha(sql) != case['sql_sha256']:
            raise ValueError(f'changed query SQL: {key}')
        text = sql.read_text()
        if case['workload'] == 'finbench':
            params = case.get('runtime_parameters')
            names = set(re.findall(r'\$([A-Za-z_]\w*)', text))
            if (not isinstance(params, dict) or not params or set(params) != names
                    or '{}' in text or case.get('parameter') != 'sample_index=1'
                    or not all(isinstance(value,(int,float,str,bool)) for value in params.values())):
                raise ValueError(f'FinBench parameterized SQL/parameters differ: {key}')
        elif case.get('runtime_parameters') or has_unrendered_parameters(text, case):
            raise ValueError(f'unrendered query parameters: {key}')
        if 'baseline_sql_path' in case or 'baseline_sql_sha256' in case:
            if not case.get('baseline_sql_path') or not case.get('baseline_sql_sha256'):
                raise ValueError(f'incomplete baseline SQL reference: {key}')
            baseline = (path.parent / case['baseline_sql_path']).resolve(strict=True)
            if sha(baseline) != case['baseline_sql_sha256']:
                raise ValueError(f'changed baseline query SQL: {key}')
            if has_unrendered_parameters(baseline.read_text(), case):
                raise ValueError(f'unrendered baseline query parameters: {key}')
    if len({c['id'] for c in cases}) != len(cases) or not cases:
        raise ValueError('duplicate case id or empty manifest')
    return cases


def config_cases(config_path: Path):
    cfg = json.loads(config_path.read_text())
    def configured_path(value: str) -> Path:
        path = Path(value).expanduser()
        return (path if path.is_absolute() else config_path.parent / path).resolve(strict=True)
    cfg['manifest'] = str(configured_path(cfg['manifest']))
    cfg['neug_root'] = str(configured_path(cfg['neug_root']))
    cfg['build_dir'] = str(configured_path(cfg['build_dir']))
    for side in ('baseline','optimized'):
        cfg['databases'][side] = {name:str(configured_path(value))
                                  for name,value in cfg['databases'][side].items()}
    for override in cfg.get('case_database_overrides',{}).values():
        for side,value in override.items():
            override[side] = str(configured_path(value))
    manifest_path = Path(cfg['manifest'])
    cases = load_frozen_cases(manifest_path)
    from collections import Counter
    counts = Counter(c['workload'] for c in cases)
    if counts != {'bi':17, 'lsqb':7, 'finbench':6, 'hetionet':26, 'tpch':15}:
        raise ValueError(f'expected the complete 71-query five-workload manifest, got {counts}')
    if any(c['workload'] == 'finbench' and c.get('baseline_sql_path') for c in cases):
        raise ValueError('FinBench must use the same baseline and optimized SQL text')
    if any(c['id'] == 'lsqb-q8' for c in cases):
        raise ValueError('LSQB Q8 must be absent')
    q3 = next(c for c in cases if c['id'] == 'lsqb-q3')
    if (q3.get('manual_optimized_query') or q3.get('baseline_sql_path')
            or q3['expected_indexes'] != ['fill_Person_countryId']):
        raise ValueError('LSQB Q3 must use the original SQL and the Person.countryId rewrite')
    for case in cases:
        for path_field, hash_field in (
            ('source_query_path','source_query_sha256'),
            ('index_setup','index_setup_sha256'),
            ('baseline_source_query_path','baseline_source_query_sha256'),
            ('optimized_source_query_path','optimized_source_query_sha256'),
            ('parameter_source_path','parameter_source_sha256'),
        ):
            if path_field in case and sha(DOCS / case[path_field]) != case.get(hash_field):
                raise ValueError(f'stale source input: {case["id"]} {path_field}; refreeze after source merge')
    for side in ('baseline','optimized'):
        if set(cfg['databases'][side]) != {'bi','lsqb','finbench','hetionet','tpch'}:
            raise ValueError(f'incomplete {side} database map')
    skip = cfg.get('skip_fill_maintainers', {'bi':True,'lsqb':False,'finbench':False,
                                             'hetionet':True,'tpch':True})
    if set(skip) != WORKLOADS or not all(isinstance(value,bool) for value in skip.values()):
        raise ValueError('skip_fill_maintainers requires a boolean for every workload')
    cfg['skip_fill_maintainers'] = skip
    if not isinstance(cfg.get('threads'),int) or cfg['threads'] < 1:
        raise ValueError('threads must be positive')
    return cfg, manifest_path, cases


def database(cfg: dict, case: dict, side: str) -> Path:
    overrides = cfg.get('case_database_overrides', {}).get(case['id'], {})
    path = Path(overrides.get(side, cfg['databases'][side][case['workload']])).resolve(strict=True)
    if not (path / 'graph.yaml').is_file():
        raise ValueError(f'missing database {path}')
    if side == 'optimized' and not (path / 'catalog_indexes.shadow').is_file():
        raise ValueError(f'missing indexed catalog {path}')
    return path


def audit(cfg: dict, manifest: Path, cases: list[dict]) -> list[dict]:
    rows = []
    for case in cases:
        baseline = database(cfg, case, 'baseline')
        optimized = database(cfg, case, 'optimized')
        if baseline == optimized:
            raise ValueError(f'baseline/optimized overlap: {case["id"]}')
        catalog = (optimized / 'catalog_indexes.shadow').read_bytes().lower()
        available = [target for target in case['expected_indexes']
                     if target.lower().encode() in catalog]
        if not available:
            raise ValueError(f'index target absent from catalog: {case["id"]}')
        if case['id'] == 'tpch-q19' and len(available) != 3:
            raise ValueError('Q19 requires all three branch indexes')
        if case['id'] == 'lsqb-q3' and b'fill_person_countryid' not in catalog:
            raise ValueError('Q3 Person.countryId index is absent')
        rows.append({'case':case['id'], 'workload':case['workload'],
                     'baseline_db':str(baseline), 'optimized_db':str(optimized),
                     'index_targets_in_catalog':available,
                     'mode':'manual_query' if case.get('manual_optimized_query') else 'automatic_rewrite',
                     'sql_sha256':case['sql_sha256'],
                     'baseline_sql_sha256':case.get('baseline_sql_sha256',case['sql_sha256'])})
    return rows


def parse_stderr(stderr: str, side: str, manual: bool, expected: list[str], case_id: str, label: str):
    spans = {}
    active = None
    content = []
    for line in stderr.splitlines():
        start = BEGIN.match(line)
        if start:
            if active is not None or start[1] in spans:
                raise ValueError('overlapping/duplicate attempt markers')
            active = start[1]; content = []; continue
        end = END.match(line)
        if end:
            if active != end[1]: raise ValueError('unmatched attempt marker')
            spans[active] = content
            active = None; content = []; continue
        if active is not None: content.append(line)
    if active is not None: raise ValueError('unterminated attempt marker')
    expected_phases = {'baseline_first','baseline_second'} if side == 'baseline' else {
        'cold','warmup','formal1','formal2','formal3','cached'}
    if set(spans) != expected_phases: raise ValueError(f'missing attempt phases: {set(spans)}')
    parsed = {}
    for phase, lines in spans.items():
        matches = [match for line in lines if (match := TIMER.search(line))]
        if any(match[1] != label for match in matches):
            raise ValueError(f'unexpected native profile label: {case_id}/{phase}')
        profiles = [float(match[2]) for match in matches]
        if any(not math.isfinite(value) or value < 0 for value in profiles):
            raise ValueError(f'invalid native profile: {case_id}/{phase}')
        hits = []
        for line in lines:
            match = SUCCESS.search(line)
            if match: hits.extend(re.findall(r'[A-Za-z0-9_.-]+', match[1]))
        hit_targets = [target for target in expected
                       if any(target.casefold() in hit.casefold() for hit in hits)]
        measured = phase in {'cold','warmup','formal1','formal2','formal3'}
        if side == 'optimized' and not manual and measured:
            expected_passes = 2 if case_id.startswith('finbench-') or case_id == 'bi-bi3' else 1
            if len(profiles) != expected_passes:
                raise ValueError(f'expected {expected_passes} native rewrite passes: {case_id}/{phase}, got {len(profiles)}')
            if not hit_targets:
                raise ValueError(f'intended index was not hit: {case_id}/{phase}')
        if phase == 'cached' and profiles:
            raise ValueError(f'cached request recompiled: {case_id}')
        parsed[phase] = {'native_pass_us':profiles,
                         'automatic_rewrite_ms':sum(profiles)/1000 if profiles and not manual else None,
                         'index_hit_targets':hit_targets,
                         'intended_index_hit':bool(hit_targets) if side == 'optimized' and not manual and measured else None,
                         'all_expected_indexes_hit':(len(hit_targets) == len(expected))
                             if side == 'optimized' and not manual else None}
    return parsed


def worker(args: argparse.Namespace) -> None:
    cfg, manifest, cases = config_cases(args.config)
    if len(args.case) != 1:
        raise ValueError('worker needs exactly one --case')
    case_id = args.case[0]
    case = next((c for c in cases if c['id'] == case_id), None)
    if case is None: raise ValueError(f'unknown case {case_id}')
    if cfg.get('cpu') is not None:
        os.sched_setaffinity(0, {cfg['cpu']})
        if os.sched_getaffinity(0) != {cfg['cpu']}:
            raise ValueError('worker CPU affinity was not applied')
    sys.path.insert(0, str(Path(cfg['build_dir']) / 'tools/python_bind'))
    sys.path.insert(1, str(Path(cfg['neug_root']) / 'tools/python_bind'))
    sys.path.insert(2, str(DOCS / 'NeuG/scripts/benchmark'))
    import run_workload as rw
    import neug
    import neug_py_bind
    binding = Path(neug_py_bind.__file__).resolve()
    wanted = (Path(cfg['build_dir']) / 'tools/python_bind').resolve()
    if wanted not in binding.parents:
        raise ValueError(f'wrong NeuG binding: {binding}')
    side = args.side
    sql_key = case.get('baseline_sql_path',case['sql_path']) if side == 'baseline' else case['sql_path']
    sql = (manifest.parent / sql_key).read_text()
    # Distinct trailing whitespace gives each formal request a different cache key.
    # The cached request repeats formal3 byte for byte to check the cache path.
    variants = {phase:sql + '\n' * count for count,phase in enumerate(
        ('warmup','formal1','formal2','formal3'),1)}
    statements = [('baseline_first',sql),('baseline_second',sql)] if side == 'baseline' else [
        ('cold',sql),*variants.items(),('cached',variants['formal3'])]
    db, conn = rw.open_neug_database(neug, str(database(cfg,case,side)), True, cfg['threads'])
    try:
        results = []
        for phase, statement in statements:
            print(f'FINAL_ATTEMPT_BEGIN {phase}',file=sys.stderr,flush=True)
            started = time.perf_counter_ns()
            params = case.get('runtime_parameters', {})
            result = rw.execute_neug(conn, statement, params, 'read')
            rows = rw.materialize_rows(result,0)
            request_ms = (time.perf_counter_ns()-started)/1e6
            print(f'FINAL_ATTEMPT_END {phase}',file=sys.stderr,flush=True)
            ordered = bool(re.search(r'\bORDER\s+BY\b',statement,re.I))
            results.append({'phase':phase,'request_ms':request_ms,'row_count':len(rows),
                            'ordered':ordered,'result_sha256':canonical_result(rows,ordered),
                            'rows':rows,'sql_sha256':hashlib.sha256(statement.encode()).hexdigest()})
        print(json.dumps({'case':case['id'],'side':side,'binding':str(binding),
                          'runtime_parameters':case.get('runtime_parameters',{}),
                          'fill_maintainers_skipped':cfg['skip_fill_maintainers'][case['workload']],
                          'cpu_affinity':sorted(os.sched_getaffinity(0)),
                          'cache_bypass':'append 1, 2, 3, 4 trailing newlines' if side == 'optimized' else '',
                          'attempts':results},ensure_ascii=False,allow_nan=False),flush=True)
    finally:
        rw.close_if_possible(conn)
        rw.close_if_possible(db)


def invoke_worker(script: Path, cfg_path: Path, cfg: dict, case: dict, side: str,
                  round_no: int, output: Path):
    env = dict(os.environ)
    env.update({'TMPDIR':str(output/'tmp'),'TMP':str(output/'tmp'),'TEMP':str(output/'tmp'),
                'PYTHONDONTWRITEBYTECODE':'1','NEUG_PROFILE_INDEX_REWRITE':'1',
                'NEUG_INDEX_REWRITE_PROFILE_LABEL':f'{case["id"]}-r{round_no}-{side}',
                'NEUG_DISABLE_INDEX_REWRITE':'1' if side == 'baseline' else '0',
                'NEUG_SKIP_PROTOBUF_CHECK':'1','GLOG_logtostderr':'1'})
    if cfg['skip_fill_maintainers'][case['workload']]:
        env['NEUG_BENCHMARK_SKIP_FILL_MAINTAINERS'] = '1'
    else:
        env.pop('NEUG_BENCHMARK_SKIP_FILL_MAINTAINERS', None)
    env['LD_LIBRARY_PATH'] = str(Path(cfg['build_dir'])/'src') + os.pathsep + env.get('LD_LIBRARY_PATH','')
    command = [sys.executable,str(script),'--worker','--config',str(cfg_path),
               '--case',case['id'],'--side',side]
    result = subprocess.run(command,env=env,capture_output=True,text=True,
                            timeout=cfg.get('timeout_seconds',600))
    label = f'{case["id"]}-r{round_no}-{side}'
    (output/'logs'/f'{label}.stdout').write_text(result.stdout)
    (output/'logs'/f'{label}.stderr').write_text(result.stderr)
    if result.returncode: raise RuntimeError(f'{label} failed ({result.returncode}): {result.stderr[-2000:]}')
    payload = json.loads(result.stdout.strip().splitlines()[-1])
    profile = parse_stderr(result.stderr,side,case.get('manual_optimized_query',False),
                           case['expected_indexes'],case['id'],label)
    for attempt in payload['attempts']:
        attempt.update(profile[attempt['phase']])
    return payload


def run(args: argparse.Namespace, cfg: dict, manifest: Path, cases: list[dict], inventory: list[dict]):
    output = output_directory(args.output)
    for case in cases:
        for side in ('baseline','optimized'):
            db = database(cfg,case,side)
            if output == db or output in db.parents or db in output.parents:
                raise ValueError(f'result directory overlaps database: {output}, {db}')
    if output.exists() and not args.resume:
        raise ValueError(f'choose a fresh result directory or use --resume: {output}')
    if args.resume and not output.is_dir():
        raise ValueError(f'--resume requires an existing result directory: {output}')
    if args.expected_commit is None or not re.fullmatch(r'[0-9a-f]{40}',args.expected_commit):
        raise ValueError('--expected-commit must pin the final 40-character develop commit')
    source = Path(cfg['neug_root']).resolve(strict=True)
    commit = subprocess.check_output(['git','rev-parse','HEAD'],cwd=source,text=True).strip()
    if commit != args.expected_commit: raise ValueError(f'wrong source commit: {commit}')
    dirty = subprocess.check_output(['git','status','--porcelain','--','src','include','tools'],
                                    cwd=source,text=True).strip()
    if dirty: raise ValueError(f'uncommitted engine source changes: {dirty[:500]}')
    build = Path(cfg['build_dir']).resolve(strict=True)
    cache = (build/'CMakeCache.txt').read_text()
    if f'CMAKE_HOME_DIRECTORY:INTERNAL={source}' not in cache:
        raise ValueError('build cache points to another source tree')
    lib = build/'src/libneug.so'
    if not lib.is_file(): raise ValueError('missing final engine library')
    selected = [c for c in cases if not args.case or c['id'] in args.case]
    if len(selected) != len(args.case) and args.case:
        raise ValueError('unknown or duplicate --case')
    metadata = {'source_commit':commit,'engine_library_sha256':sha(lib),
                'runner_sha256':sha(Path(__file__).resolve()),
                'manifest_sha256':sha(manifest),'threads':cfg['threads'],
                'cpu_affinity':[cfg['cpu']] if cfg.get('cpu') is not None else None,
                'fill_maintainers_skipped_by_workload':cfg['skip_fill_maintainers'],
                'parameter_boundary':'Each case freezes one sample; BI2 and BI13 use sample_index=1. FinBench keeps current parameterized SQL and binds sample_index=1 values identically on baseline and optimized.',
                'parameter_samples':{c['id']:c['parameter'] for c in selected},
                'runtime_parameter_sha256':{c['id']:hashlib.sha256(json.dumps(c.get('runtime_parameters',{}),sort_keys=True).encode()).hexdigest() for c in selected},
                'cold_independent_processes':args.cold_repeats,
                'warm_change':'warmup/formal1/formal2/formal3 append 1/2/3/4 trailing newlines; exact text SHA recorded per attempt',
                'formal_samples_per_round':3,
                'timing_boundary':'native rewrite visits summed within one compile; request_ms includes fetch',
                'catalogs':{str(database(cfg,c,'optimized')):sha(database(cfg,c,'optimized')/'catalog_indexes.shadow')
                            for c in selected},'inventory':inventory}
    if args.resume:
        previous = json.loads((output/'run.json').read_text())
        if previous != metadata:
            raise ValueError('resume rejected: source, build, manifest, database, protocol, or runner changed')
        if (output/'summary.csv').exists():
            raise ValueError('resume rejected: result directory is already complete')
    else:
        output.mkdir(parents=True)
        (output/'tmp').mkdir()
        (output/'logs').mkdir()
        (output/'run.json').write_text(json.dumps(metadata,ensure_ascii=False,indent=2)+'\n')
    script = Path(__file__).resolve()
    records = []
    for case in selected:
        completed = output/f'{case["id"]}.json'
        if args.resume and completed.exists():
            record = json.loads(completed.read_text())
            if (record.get('case') != case['id'] or record.get('workload') != case['workload']
                    or len(record.get('optimized_rounds',[])) != args.cold_repeats
                    or {a['phase'] for a in record['baseline']['attempts']} != {'baseline_first','baseline_second'}
                    or any({a['phase'] for a in run['attempts']} != {'cold','warmup','formal1','formal2','formal3','cached'}
                           for run in record['optimized_rounds'])
                    or any(not a['correctness']['passed'] for run in record['optimized_rounds']
                           for a in run['attempts'])
                    or (metadata['cpu_affinity'] is not None and any(
                        payload.get('cpu_affinity') != metadata['cpu_affinity'] for payload in
                        [record['baseline'],*record['optimized_rounds']]))):
                raise ValueError(f'unsafe completed record: {case["id"]}')
            records.append(record)
            print(f'resumed {case["id"]} ({len(records)}/{len(selected)})',flush=True)
            continue
        baseline = invoke_worker(script,args.config,cfg,case,'baseline',0,output)
        baseline_rows = baseline['attempts'][-1]['rows']
        if baseline['attempts'][0]['ordered'] != baseline['attempts'][-1]['ordered']:
            raise ValueError(f'baseline ordering changed: {case["id"]}')
        compare_results(baseline['attempts'][0]['rows'], baseline_rows,
                        baseline['attempts'][-1]['ordered'])
        rounds = []
        for round_no in range(args.cold_repeats):
            optimized = invoke_worker(script,args.config,cfg,case,'optimized',round_no,output)
            for attempt in optimized['attempts']:
                if attempt['ordered'] != baseline['attempts'][-1]['ordered']:
                    raise ValueError(f'ordering mode differs: {case["id"]}')
                comparison = compare_results(baseline_rows,attempt['rows'],attempt['ordered'])
                attempt['correctness'] = comparison
                del attempt['rows']
            rounds.append(optimized)
        for attempt in baseline['attempts']: del attempt['rows']
        record = {'case':case['id'],'workload':case['workload'],
                  'mode':'manual_query' if case.get('manual_optimized_query') else 'automatic_rewrite',
                  'baseline':baseline,'optimized_rounds':rounds}
        temporary = output/f'{case["id"]}.json.tmp'
        temporary.write_text(json.dumps(record,ensure_ascii=False,indent=2)+'\n')
        temporary.replace(completed)
        records.append(record)
        print(f'completed {case["id"]} ({len(records)}/{len(selected)})',flush=True)
    rows = []
    for record in records:
        baseline = {a['phase']:a for a in record['baseline']['attempts']}
        rounds = [{a['phase']:a for a in run['attempts']} for run in record['optimized_rounds']]
        opt_cached = statistics.mean(run['cached']['request_ms'] for run in rounds)
        formal = [run[phase] for run in rounds for phase in ('formal1','formal2','formal3')]
        automated = record['mode'] == 'automatic_rewrite'
        rows.append({
            'case':record['case'], 'workload':record['workload'],'mode':record['mode'],
            'baseline_first_request_ms':baseline['baseline_first']['request_ms'],
            'baseline_second_request_ms':baseline['baseline_second']['request_ms'],
            'optimized_first_request_ms_mean':statistics.mean(run['cold']['request_ms'] for run in rounds),
            'optimized_forced_warm_request_ms_mean':statistics.mean(a['request_ms'] for a in formal),
            'optimized_cached_execution_ms_mean':opt_cached,
            'cached_speedup':baseline['baseline_second']['request_ms']/opt_cached,
            'cold_rewrite_ms_mean':statistics.mean(run['cold']['automatic_rewrite_ms'] for run in rounds) if automated else '',
            'cold_rewrite_ms_max':max(run['cold']['automatic_rewrite_ms'] for run in rounds) if automated else '',
            'formal_rewrite_samples':len(formal) if automated else '',
            'formal_rewrite_ms_mean':statistics.mean(a['automatic_rewrite_ms'] for a in formal) if automated else '',
            'formal_rewrite_ms_max':max(a['automatic_rewrite_ms'] for a in formal) if automated else '',
            'correct':all(a['correctness']['passed'] for run in rounds for a in run.values()),
            'index_hit':(all(run[phase]['intended_index_hit'] for run in rounds
                             for phase in ('cold','warmup','formal1','formal2','formal3')) if automated else ''),
            'all_expected_indexes_hit':(all(run[phase]['all_expected_indexes_hit']
                             for run in rounds for phase in ('cold','warmup','formal1','formal2','formal3')) if automated else ''),
        })
    display_tmp = output/'summary-display.csv.tmp'
    with display_tmp.open('w',newline='') as handle:
        writer=csv.DictWriter(handle,fieldnames=list(rows[0]))
        writer.writeheader()
        for row in rows:
            writer.writerow({key:f'{value:.3f}' if isinstance(value,float) else value
                             for key,value in row.items()})
    display_tmp.replace(output/'summary-display.csv')
    summary_tmp = output/'summary.csv.tmp'
    with summary_tmp.open('w',newline='') as handle:
        writer=csv.DictWriter(handle,fieldnames=list(rows[0]))
        writer.writeheader();writer.writerows(rows)
    summary_tmp.replace(output/'summary.csv')
    print(f'PASS: {len(records)} cases, {args.cold_repeats} cold round(s) and {3*args.cold_repeats} formal rewrite samples per automatic case',flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config',type=Path,required=True)
    parser.add_argument('--case',action='append',default=[])
    parser.add_argument('--side',choices=('baseline','optimized'))
    parser.add_argument('--output',type=Path)
    parser.add_argument('--expected-commit')
    parser.add_argument('--resume',action='store_true',
                        help='continue an interrupted run only if all pinned metadata match')
    parser.add_argument('--cold-repeats',type=int,default=1,
                        help='independent cold processes per query; default 1, use 3 for outliers')
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument('--dry-run',action='store_true')
    modes.add_argument('--run',action='store_true')
    modes.add_argument('--worker',action='store_true')
    args = parser.parse_args()
    cfg,manifest,cases=config_cases(args.config)
    audit_cases = cases if not args.case else [c for c in cases if c['id'] in args.case]
    if args.case and len(audit_cases) != len(args.case):
        raise ValueError('unknown or duplicate --case')
    inventory = [] if args.worker else audit(cfg,manifest,audit_cases)
    if args.dry_run:
        from collections import Counter
        print(json.dumps({'cases':len(cases),'workloads':dict(Counter(c['workload'] for c in cases)),
                          'manual_cases':[c['id'] for c in cases if c.get('manual_optimized_query')],
                          'targets_present':len(inventory),'excluded':['lsqb-q8']},ensure_ascii=False))
    elif args.worker:
        if not args.case or len(args.case)!=1 or not args.side:
            raise ValueError('worker needs one --case and --side')
        worker(args)
    else:
        if args.output is None: raise ValueError('--output is required')
        if args.cold_repeats < 1 or (cfg.get('cpu') is not None and cfg['cpu'] not in os.sched_getaffinity(0)):
            raise ValueError('threads and cold repeats must be positive')
        run(args,cfg,manifest,cases,inventory)

if __name__ == '__main__':
    main()
