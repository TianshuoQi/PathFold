#!/usr/bin/env python3
"""Prepare and run Exp1 Part1 BI pairs in a user-selected root directory.

SF1 validates the same flow used for the formal SF10 experiment. Source databases
are copied offline and never opened by the measurement engines. Current query
files are snapshotted for each run; historical embedded manifest SQL is not used.
"""
from __future__ import annotations
import argparse
import csv
import datetime as dt
import fcntl
import importlib.util
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
import time

REPO = Path(__file__).resolve().parents[4]
spec = importlib.util.spec_from_file_location('exp1_common', REPO/'experiments/_shared/scripts/benchmark/run_query_speedup.py')
common = importlib.util.module_from_spec(spec)
spec.loader.exec_module(common)
QUERIES = tuple(q for q in range(1,21) if q not in (1,7,18))
EXCLUDED = {'neo4j': (), 'kuzu': (15,19,20)}
VARIANTS = {2:'2a',8:'8a',10:'10a',14:'14a',15:'15a',16:'16a',19:'19a',20:'20a'}
STATIC = {'neo4j': (2,3,4,5,6,8,9,10,11,12,13,14,16,17,19,20),
          'kuzu': (2,3,4,5,6,8,9,10,11,12,13,14,16,17)}
DYNAMIC = (2,8,12,13,15,16)
COUNTS = {'bi-sf1':[2997352,17196776], 'bi-sf10':[27231349,170343945]}


def selected(system, queries=None):
    return [q for q in (QUERIES if queries is None else queries) if q not in EXCLUDED[system]]

def db_path(root,system,dataset,side):
    return Path(root)/'experiments/exp1/part1'/system/dataset/side


def source_file(system,kind,q):
    name=f'bi-{q}.cypher'
    return REPO/('Neo4j' if system=='neo4j' else 'Kuzu')/'queries'/kind/'ldbc-bi'/name


def index_file(system,q,parameter=False):
    return REPO/('Neo4j' if system=='neo4j' else 'Kuzu')/'queries/index/ldbc-bi'/f'bi{q}'/('parameter.cypher' if parameter else 'index.cypher')


def index_files(system,q):
    """Static index files of one query: index.cypher first, then the other files in its folder."""
    folder=index_file(system,q).parent
    extra=sorted(p for p in folder.glob('*.cypher') if p.name not in ('index.cypher','parameter.cypher'))
    return [p for p in [folder/'index.cypher'] if p.exists()]+extra


def strip(text): return re.sub(r'//[^\n]*','',re.sub(r'/\*.*?\*/','',text,flags=re.S)).strip().rstrip(';')


def source(path):
    # Snapshot the current file, not an embedded historical query.
    text=path.read_text()
    return {'path':str(path.relative_to(REPO)), 'text':text, 'sha256':common.digest(text.encode())}


def snapshot(system, queries=None):
    files={}
    for q in selected(system, queries):
        for kind in ('baseline','optimized'):
            p=source_file(system,kind,q);files[str(p.relative_to(REPO))]=source(p)
    for q in STATIC[system]:
        for p in index_files(system,q):files[str(p.relative_to(REPO))]=source(p)
    for q in DYNAMIC:
        if q in selected(system, queries):
            p=index_file(system,q,q!=15);files[str(p.relative_to(REPO))]=source(p)
    return files


def copy_database(src,dst):
    """Copy an offline store once, with no hard links and no source mutation."""
    src=src.resolve();dst=dst.resolve()
    if src==dst or src in dst.parents or dst in src.parents:
        raise ValueError('source and destination databases must be independent')
    receipt=dst.parent/(dst.name+'-copy.json')
    if dst.exists():
        if not receipt.exists() or json.loads(receipt.read_text())['source']!=str(src):
            raise ValueError(f'destination exists without matching copy provenance: {dst}')
        return
    if not src.is_dir(): raise FileNotFoundError(src)
    dst.parent.mkdir(parents=True,exist_ok=True)
    locks=[p for p in [src/'.lock',src/'data/databases/neo4j/database_lock',src/'data/databases/store_lock'] if p.exists()]
    handles=[]
    try:
        for p in locks:
            h=p.open('rb');handles.append(h)
            fcntl.flock(h,fcntl.LOCK_SH|fcntl.LOCK_NB)
            fcntl.lockf(h,fcntl.LOCK_SH|fcntl.LOCK_NB)
        subprocess.run(['cp','-a','--reflink=auto',str(src),str(dst)],check=True)
        receipt.write_text(json.dumps({'source':str(src),'destination':str(dst),
            'copied_at':dt.datetime.now(dt.timezone.utc).isoformat(),'method':'cp -a --reflink=auto'},indent=2)+'\n')
    finally:
        for h in handles:h.close()


def collect_parameters(dataset,bi12=None):
    """Keep ten shared inputs per selected query, with the original source rows."""
    path=REPO/'parameters'/dataset/'experiment-benchmark.csv'
    with path.open(newline='') as h: rows=list(csv.DictReader(h,delimiter='|'))
    result=[]
    for q in QUERIES:
        name='bi-'+VARIANTS.get(q,str(q))
        matches=[dict(r,query=f'bi-{q}') for r in rows if r['query']==name]
        if q==12 and not matches and bi12 is not None: matches=bi12
        if len(matches)!=10: raise ValueError(f'{dataset}/BI{q}: expected ten parameter rows, got {len(matches)}')
        result.extend(matches)
    return result


def bindings(row,system):
    result={}
    for typed,value in json.loads(row['parameters']).items():
        key,kind=typed.split(':',1)
        if kind in ('INT','LONG','ID'): value=int(value)
        elif kind=='STRING[]': value=value.split(';') if value else []
        elif kind in ('DATE','DATETIME'):
            value=dt.datetime.fromisoformat(value.replace('Z','+00:00'))
            if system=='neo4j': value=value.replace(tzinfo=dt.timezone.utc) if value.tzinfo is None else value
            else: value=value.astimezone(dt.timezone.utc).replace(tzinfo=None) if value.tzinfo else value
        result[key]=value
    return result


def config_for(args,system):
    return {'timeout_seconds':args.timeout,'isolated_query_sessions':True,'kuzu_threads':args.kuzu_threads,
        'paths':{'database_root':str(args.root_dir),'neo4j_home':str(args.neo4j_home),
                 'java_home':str(args.java_home),'plugin_dirs':[str(p) for p in args.plugin_dir]},
        'databases':{system:{f'bi_{side}':str(db_path(args.root_dir,system,args.dataset,side)) for side in ('baseline','optimized')}}}


def sampled_bi12(engine):
    """SF1 has no committed official BI12 rows: derive validation-only inputs."""
    _,languages=engine.execute('MATCH(p:Post) RETURN p.language AS language,count(*) AS n ORDER BY n DESC,language ASC LIMIT 10',{},timed=False)
    _,bounds=engine.execute('MATCH(m:Message) RETURN min(m.creationDate),max(m.creationDate)',{},timed=False)
    start=dt.datetime.fromisoformat(re.sub(r'(\.\d{6})\d+',r'\1',bounds[0][0]).replace('Z','+00:00'))
    end=dt.datetime.fromisoformat(re.sub(r'(\.\d{6})\d+',r'\1',bounds[0][1]).replace('Z','+00:00'))
    result=[]
    usable=[r[0] for r in languages if r[0]]
    for i in range(10):
        value={'startDate:DATE':(start+(end-start)*(i+1)/12).date().isoformat(),
               'lengthThreshold:INT':str((i+1)*10),'languages:STRING[]':';'.join(usable[i%len(usable):i%len(usable)+3])}
        result.append({'query':'bi-12','source_file':'generated-bi12-sf1-validation.json','source_line':str(i+1),
            'sample_index':str(i+1),'parameters':json.dumps(value,separators=(',',':'))})
    evidence={'purpose':'SF1 flow validation only; not official parameter-generator samples',
              'database_counts':COUNTS['bi-sf1'],'languages':languages,'date_bounds':bounds,'rows':result}
    return result,evidence


def execute_query(engine,text,params,timed=True):
    names=set(re.findall(r'\$([A-Za-z_]\w*)',strip(text)))
    return engine.execute(strip(text),{k:v for k,v in params.items() if k in names},timed=timed)


def materialization_signature(files):
    return common.digest(json.dumps({k:v['sha256'] for k,v in files.items()
        if '/index/' in k},sort_keys=True).encode())


def measure(engine,args,rows,files,output):
    targets=[q for q in selected(engine.system, getattr(args,'queries',None)) if not getattr(args,'measure_queries',()) or q in args.measure_queries]
    def text(p): return files[str(p.relative_to(REPO))]['text']
    def setup(p,params=None,context=None):
        params=params or {};context=context or {}
        event={'path':str(p.relative_to(REPO)),**context,'parameter_values':common.safe(params)}
        common.emit(output/'execution.jsonl',{'event':'index-build-start',**event})
        before=time.monotonic();engine.setup(files[str(p.relative_to(REPO))],params)
        record={**event,'seconds':time.monotonic()-before,'status':'PASS'}
        common.emit(output/'setup.jsonl',record)
        common.emit(output/'execution.jsonl',{'event':'index-build-finish',**record})

    active_parameters={}
    reuse_prepared=False
    if engine.system in ('kuzu','neo4j') and engine.side=='optimized' and getattr(args,'resume',False):
        previous=getattr(args,'previous_sources',{})
        indexes=lambda sources:{k:v['sha256'] for k,v in sources.items() if '/index/' in k}
        ready=output/'readiness.json';runtime=output/'runtime.json';events=output/'execution.jsonl'
        if previous and indexes(previous)==indexes(files) and ready.exists() and runtime.exists() and events.exists():
            readiness=json.loads(ready.read_text());old_runtime=json.loads(runtime.read_text())
            last_build={}
            for record in map(json.loads,events.read_text().splitlines()):
                if record['event'].startswith('index-build-'):last_build[record['path']]=record
            reuse_prepared=(readiness.get('status')=='PASS' and readiness.get('queries')==selected(engine.system, getattr(args,'queries',None))
                and all(old_runtime.get(k)==engine.runtime.get(k) for k in ('database','query_threads','database_threads'))
                and bool(last_build) and all(r['event']=='index-build-finish' for r in last_build.values()))
            if reuse_prepared:
                for record in map(json.loads,(output/'setup.jsonl').read_text().splitlines()):
                    if record.get('phase')=='parameter-build':
                        active_parameters[int(record['query'][2:])]=record['parameter']
                print(f'{engine.system}/optimized: reuse verified persisted indexes and parameter state',flush=True)
    if engine.side=='optimized':
        for q in (() if reuse_prepared else STATIC[engine.system]):
            for p in index_files(engine.system,q):
                setup(p,context={'query':f'BI{q}','phase':'static-build'})
        # Initialize parameter 1 once for readiness. Its state is reused for
        # that parameter's warmup + three timed executions, not rebuilt again.
        for q in (() if reuse_prepared else DYNAMIC):
            if q in getattr(args,'setup_queries',selected(engine.system, getattr(args,'queries',None))):
                row=next(r for r in rows if r['query']==f'bi-{q}')
                setup(index_file(engine.system,q,q!=15),bindings(row,engine.system),
                      {'query':f'BI{q}','phase':'parameter-build','parameter':int(row['sample_index'])})
                active_parameters[q]=int(row['sample_index'])
        if engine.system=='kuzu':engine.execute('CHECKPOINT',{},timed=False)
        plans=[]
        for q in getattr(args,'setup_queries',selected(engine.system, getattr(args,'queries',None))):
            row=next(r for r in rows if r['query']==f'bi-{q}')
            _,plan=execute_query(engine,'EXPLAIN '+text(source_file(engine.system,'optimized',q)),bindings(row,engine.system),False)
            plans.append({'query':f'BI{q}','plan':plan})
        (output/'readiness.json').write_text(json.dumps({'status':'PASS','queries':selected(engine.system, getattr(args,'queries',None)),
            'shared_root_post':'BI3','all_static_and_initial_parameter_setups_completed':True,
            'setup_queries':list(getattr(args,'setup_queries',selected(engine.system,getattr(args,'queries',None)))),
            'reused_persisted_indexes':reuse_prepared,'parameter_state':active_parameters,
            'prepared_gds_projections':[],
            'query_plans':plans})+'\n')
    (output/'runtime.json').write_text(json.dumps(common.safe(engine.runtime),indent=2)+'\n')
    completed={}
    if (output/'samples.jsonl').exists():
        for line in (output/'samples.jsonl').read_text().splitlines():
            item=json.loads(line)
            completed[(item['query'],item['phase'],item['iteration'],item['parameter'])]=item
    index_signature=materialization_signature(files)
    for q in selected(engine.system, getattr(args,'queries',None)):
        if engine.side=='optimized' and q in getattr(args,'defer_queries',()):
            common.emit(output/'execution.jsonl',{'event':'query-deferred','query':f'BI{q}','reason':'user requested'})
            print(f'{engine.system}/optimized/BI{q}: deferred by user',flush=True)
            continue
        spec=getattr(args,'query_protocol',{}).get(str(q),{})
        phases=[('warmup',spec.get('warmups',args.warmups)),('performance',spec.get('repetitions',args.repetitions))]
        cases=[r for r in rows if r['query']==f'bi-{q}']
        if 'parameters' in spec:
            # Explicit sample indexes (Exp-6 subsets), measured in this order.
            by_index={int(r['sample_index']):r for r in cases}
            cases=[by_index[i] for i in spec['parameters']]
        else:
            cases=cases[:spec.get('cases',args.cases)]
        query_hash=common.digest((text(source_file(engine.system,engine.side,q))+
            (index_signature if engine.side=='optimized' else '')).encode())
        if q not in targets:
            for row in cases:
                for phase,n in phases:
                    for iteration in range(1,n+1):
                        cached=completed.get((f'BI{q}',phase,iteration,int(row['sample_index'])))
                        if not cached or cached.get('query_sha256')!=query_hash or cached['parameters']!=json.loads(row['parameters']):
                            raise ValueError(f'BI{q}: cannot leave an unmeasured query without matching completed samples')
            continue
        # The parameter is the OUTER loop: build once, warm up once, measure
        # three times without modifying the materialization, then advance.
        for row in cases:
            parameter=int(row['sample_index']);params=bindings(row,engine.system)
            cached_case=[completed.get((f'BI{q}',phase,i,parameter))
                for phase,n in phases for i in range(1,n+1)]
            if all(r and r.get('query_sha256')==query_hash and r['parameters']==json.loads(row['parameters']) for r in cached_case):
                print(f'{engine.system}/{engine.side}/BI{q}/parameter{parameter}: reuse completed case',flush=True)
                continue
            context={'query':f'BI{q}','parameter':parameter,'phase':'parameter-build'}
            if engine.side=='optimized' and q in DYNAMIC and active_parameters.get(q)!=parameter:
                setup(index_file(engine.system,q,q!=15),params,context)
                active_parameters[q]=parameter
            for phase,n in phases:
                for iteration in range(1,n+1):
                    cached=completed.get((f'BI{q}',phase,iteration,parameter))
                    if cached and cached.get('query_sha256')==query_hash and cached['parameters']==json.loads(row['parameters']):
                        print(f'{engine.system}/{engine.side}/BI{q}/{phase}/{parameter}: reuse completed sample',flush=True)
                        continue
                    event={'query':f'BI{q}','phase':phase,'iteration':iteration,'parameter':parameter}
                    common.emit(output/'execution.jsonl',{'event':'query-start',**event})
                    if hasattr(engine,'query_context'):engine.query_context=event
                    seconds,values=execute_query(engine,text(source_file(engine.system,engine.side,q)),params)
                    common.emit(output/'samples.jsonl',{**event,'parameters':json.loads(row['parameters']),
                        'seconds':seconds,'rows':values,'query_sha256':query_hash,
                        'schedule':'parameter-major-build-once'})
                    common.emit(output/'execution.jsonl',{'event':'query-finish',**event,'seconds':seconds,'rows':len(values)})
                    print(f'{engine.system}/{engine.side}/BI{q}/{phase}/round{iteration}/parameter{parameter}: {seconds:.6f}s rows={len(values)}',flush=True)


def weighted_preflight(engine,rows,files,output):
    """Exercise parameter changes and repeated GDS graph replacement before the batch."""
    for q in (15,19,20):
        if str(source_file('neo4j','baseline',q).relative_to(REPO)) not in files:continue
        cases=[r for r in rows if r['query']==f'bi-{q}']
        for i,row in enumerate([cases[0],cases[1],cases[0]],1):
            path=source_file('neo4j','baseline',q)
            seconds,values=execute_query(engine,files[str(path.relative_to(REPO))]['text'],bindings(row,'neo4j'))
            common.emit(output/'weighted-preflight.jsonl',{'query':f'BI{q}','invocation':i,
                'parameter':int(row['sample_index']),'seconds':seconds,'rows':values,
                'isolated_auto_commit_session':True,'status':'PASS'})
            print(f'weighted preflight BI{q}/{i}: {seconds:.3f}s rows={len(values)}',flush=True)


def acceptance(args,system,run):
    def read(side):
        samples={}
        for line in (run/side/'samples.jsonl').read_text().splitlines():
            row=json.loads(line)
            samples[(row['query'],row['phase'],row['iteration'],row['parameter'])]=row
        return sorted(samples.values(),key=lambda r:(r['query'],0 if r['phase']=='warmup' else 1,r['iteration'],r['parameter']))
    base,opt=read('baseline'),read('optimized');result=[]
    for q in selected(system, getattr(args,'queries',None)):
        a=[r for r in base if r['query']==f'BI{q}'];b=[r for r in opt if r['query']==f'BI{q}']
        if q in getattr(args,'defer_queries',()):
            result.append({'system':system,'dataset':args.dataset,'query':f'BI{q}',
                'baseline_seconds':None,'optimized_seconds':None,'speedup':None,'correctness':'DEFERRED'})
            continue
        expected=args.cases*(args.warmups+args.repetitions)
        if len(a)!=expected or len(b)!=expected:raise ValueError(f'BI{q}: incomplete samples')
        for x,y in zip(a,b):
            for key in ('phase','iteration','parameter','parameters'):
                if x[key]!=y[key]:raise ValueError(f'BI{q}: sample identity mismatch')
            if not common.equal(x['rows'],y['rows']):raise ValueError(f'BI{q}: baseline/optimized mismatch: {x["rows"][:3]} != {y["rows"][:3]}')
        mean=lambda samples:sum(r['seconds'] for r in samples if r['phase']=='performance')/sum(r['phase']=='performance' for r in samples)
        bt,ot=mean(a),mean(b)
        result.append({'system':system,'dataset':args.dataset,'query':f'BI{q}','baseline_seconds':bt,
                       'optimized_seconds':ot,'speedup':bt/ot,'correctness':'PASS'})
    (run/'acceptance.json').write_text(json.dumps(result,indent=2)+'\n')
    with (run/'query-times.csv').open('w',newline='') as h:
        w=csv.DictWriter(h,fieldnames=list(result[0]));w.writeheader();w.writerows(result)
    return result


def watch_progress(args,systems):
    """Follow completed sample records without sharing a database connection."""
    offsets={};seen={};locks={}
    while True:
        finished=0
        for system in systems:
            run=db_path(args.root_dir,system,args.dataset,'baseline').parent/'runs'/args.run_id
            if not run.exists():continue
            if system not in locks:
                h=(run/'.progress-monitor.lock').open('a')
                fcntl.flock(h,fcntl.LOCK_EX|fcntl.LOCK_NB);locks[system]=h
            changed=False
            for side in ('baseline','optimized'):
                key=(system,side);path=run/side/'samples.jsonl'
                if not path.exists():continue
                with path.open() as handle:
                    handle.seek(offsets.get(key,0))
                    while True:
                        position=handle.tell();line=handle.readline()
                        if not line or not line.endswith('\n'):
                            offsets[key]=position;break
                        row=json.loads(line)
                        seen.setdefault(key,set()).add((row['query'],row['phase'],row['iteration'],row['parameter']))
                        expected=len(selected(system, getattr(args,'queries',None)))*args.cases*(args.warmups+args.repetitions)
                        message=(f"{system}/{side} {row['query']} {row['phase']} "
                                 f"round={row['iteration']} parameter={row['parameter']} "
                                 f"seconds={row['seconds']:.6f} rows={len(row['rows'])} "
                                 f"completed={len(seen[key])}/{expected}")
                        with (run/'progress.log').open('a') as log:log.write(message+'\n')
                        print(message,flush=True);changed=True
            if changed:
                state={'dataset':args.dataset,'system':system,
                    'expected_per_side':len(selected(system, getattr(args,'queries',None)))*args.cases*(args.warmups+args.repetitions),
                    'completed':{side:len(seen.get((system,side),set())) for side in ('baseline','optimized')},
                    'updated_at':dt.datetime.now(dt.timezone.utc).isoformat()}
                (run/'progress.json').write_text(json.dumps(state,indent=2)+'\n')
            if (run/'acceptance.json').exists():finished+=1
        if finished==len(systems):return
        time.sleep(2)


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--root-dir',type=Path,required=True)
    p.add_argument('--dataset',choices=COUNTS,required=True)
    p.add_argument('--systems',default='neo4j,kuzu')
    p.add_argument('--source-root',type=Path,help='offline source: <source-root>/<system>/bi-baseline')
    p.add_argument('--neo4j-home',type=Path,default=os.environ.get('NEO4J_HOME'),help='default: $NEO4J_HOME; required with --systems neo4j')
    p.add_argument('--java-home',type=Path,default=os.environ.get('JAVA_HOME'),help='default: $JAVA_HOME; required with --systems neo4j')
    p.add_argument('--plugin-dir',type=Path,action='append',default=[])
    p.add_argument('--queries',help='comma-separated BI numbers; Kuzu exclusions are applied automatically; full static setup is retained')
    p.add_argument('--cases',type=int,default=10)
    p.add_argument('--warmups',type=int,default=1)
    p.add_argument('--repetitions',type=int,default=3)
    p.add_argument('--timeout',type=int,default=1800)
    p.add_argument('--kuzu-threads',type=int,default=8,help='same database/connection execution threads for both Kuzu sides (default: 8)')
    p.add_argument('--weighted-preflight',action='store_true',help='verify baseline BI15/19/20 with parameter 1,2,1 before the full batch')
    p.add_argument('--resume',action='store_true',help='reuse completed samples from the specified run-id')
    p.add_argument('--defer-queries',default='',help='comma-separated BI numbers to defer on optimized; retain samples and mark incomplete')
    p.add_argument('--measure-queries',default='',help='comma-separated BI numbers to remeasure; all other queries must have valid completed samples')
    p.add_argument('--parameters-file',type=Path,help='explicit shared parameter manifest for a separate resampling study')
    p.add_argument('--run-id',default=dt.datetime.now().strftime('%Y%m%dT%H%M%S'))
    mode=p.add_mutually_exclusive_group(required=True)
    mode.add_argument('--watch-progress',action='store_true');mode.add_argument('--plan',action='store_true');mode.add_argument('--prepare-only',action='store_true');mode.add_argument('--run',action='store_true')
    args=p.parse_args();args.root_dir=args.root_dir.expanduser().resolve()
    if 'neo4j' in args.systems.split(',') and (args.neo4j_home is None or args.java_home is None):
        p.error('--neo4j-home and --java-home (or NEO4J_HOME and JAVA_HOME) are required with --systems neo4j')
    if args.queries:
        try: args.queries=tuple(dict.fromkeys(int(q) for q in args.queries.split(',')))
        except ValueError: p.error('--queries requires comma-separated integer query numbers')
        if any(q not in QUERIES for q in args.queries): p.error('unsupported BI query')
    else: args.queries=None
    if args.parameters_file:
        args.parameters_file=args.parameters_file.expanduser().resolve()
        if not args.parameters_file.is_file():p.error('--parameters-file does not exist')
    try:args.defer_queries=tuple(int(q) for q in args.defer_queries.split(',') if q)
    except ValueError:p.error('--defer-queries requires comma-separated integer query numbers')
    if any(q not in QUERIES for q in args.defer_queries):p.error('unsupported deferred BI query')
    try:args.measure_queries=tuple(int(q) for q in args.measure_queries.split(',') if q)
    except ValueError:p.error('--measure-queries requires comma-separated integer query numbers')
    if any(q not in QUERIES for q in args.measure_queries):p.error('unsupported measured BI query')
    if args.measure_queries and not args.resume:p.error('--measure-queries requires --resume')
    logging.getLogger('neo4j.notifications').setLevel(logging.ERROR)
    systems=args.systems.split(',')
    if len(set(systems))!=len(systems) or any(s not in EXCLUDED for s in systems):p.error('supported systems: neo4j,kuzu')
    if not 1<=args.cases<=10 or args.warmups<0 or args.repetitions<1:p.error('invalid sampling protocol')
    if args.kuzu_threads<1:p.error('--kuzu-threads must be positive')
    if any(not selected(system,args.queries) for system in systems):p.error('query selection is empty for a requested system')
    if args.watch_progress:
        watch_progress(args,systems);return
    for system in systems:
        files=snapshot(system,args.queries)
        print(system,args.dataset,len(selected(system, getattr(args,'queries',None))), 'queries',db_path(args.root_dir,system,args.dataset,'baseline'),flush=True)
    if args.plan:return
    for system in systems:
        base=db_path(args.root_dir,system,args.dataset,'baseline');opt=db_path(args.root_dir,system,args.dataset,'optimized')
        if args.source_root:copy_database(args.source_root/system/'bi-baseline',base)
        copy_database(base,opt)
        if args.prepare_only:continue
        files=snapshot(system,args.queries)
        temp=base.parent/'tmp';temp.mkdir(exist_ok=True)
        for key in ('TMPDIR','TMP','TEMP'):os.environ[key]=str(temp)
        os.environ['JAVA_TOOL_OPTIONS']='-Djava.io.tmpdir='+str(temp)
        run=base.parent/'runs'/args.run_id;run.mkdir(parents=True,exist_ok=args.resume)
        if (run/'run.json').exists():
            previous=json.loads((run/'run.json').read_text())
            if previous.get('queries')!=selected(system,args.queries):
                raise ValueError('query scope changed; use a fresh run-id')
        args.previous_sources=json.loads((run/'queries.json').read_text()) if args.resume and (run/'queries.json').exists() else {}
        (run/'runner.py').write_text(Path(__file__).read_text())
        archive=run/'query-sources';archive.mkdir(exist_ok=True)
        for item in files.values():
            (archive/(item['sha256']+'.cypher')).write_text(item['text'])
        (run/'queries.json').write_text(json.dumps(files,indent=2)+'\n')
        if (run/'run.json').exists():
            previous=json.loads((run/'run.json').read_text())
            for key,current in [('dataset',args.dataset),('system',system),('root_dir',str(args.root_dir))]:
                if previous[key]!=current:raise ValueError('resume identity mismatch: '+key)
            if system=='kuzu' and previous.get('kuzu_threads',1)!=args.kuzu_threads:
                raise ValueError('Kuzu thread count changed; use a fresh run-id without reusing old samples')
            if previous.get('schedule')!='parameter-major-build-once':
                raise ValueError('cannot mix round-major samples with the parameter-major build-once protocol; use a new run-id')
            common.emit(run/'protocol-history.jsonl',previous)
        (run/'run.json').write_text(json.dumps({'dataset':args.dataset,'system':system,'queries':selected(system, getattr(args,'queries',None)),
            'cases':args.cases,'warmups':args.warmups,'repetitions':args.repetitions,
            'deferred_queries':list(args.defer_queries),
            'measured_queries':list(args.measure_queries) if args.measure_queries else selected(system, getattr(args,'queries',None)),
            'parameter_source':str(args.parameters_file) if args.parameters_file else str(REPO/'parameters'/args.dataset/('exp1-part1.csv' if args.dataset=='bi-sf10' else 'exp1-validation.csv')),
            'kuzu_threads':args.kuzu_threads if system=='kuzu' else None,'schedule':'parameter-major-build-once','root_dir':str(args.root_dir),
            'purpose':'flow-validation' if args.dataset=='bi-sf1' else 'formal-performance',
            'source_root':str(args.source_root),'command':sys.argv,'query_commit':subprocess.check_output(['git','rev-parse','HEAD'],cwd=REPO,text=True).strip()},indent=2)+'\n')
        parameter_path=args.parameters_file or REPO/'parameters'/args.dataset/('exp1-part1.csv' if args.dataset=='bi-sf10' else 'exp1-validation.csv')
        for side in ('baseline','optimized'):
            output=run/side;output.mkdir(exist_ok=args.resume)
            with common.Engine(system,'bi',side,config_for(args,system),output) as engine:
                if side=='baseline':
                    _,nodes=engine.execute('MATCH(n) RETURN count(n)',{},timed=False)
                    _,edges=engine.execute('MATCH()-[r]->() RETURN count(r)',{},timed=False)
                    if [nodes[0][0],edges[0][0]]!=COUNTS[args.dataset]:raise ValueError('source graph size mismatch')
                    engine.runtime['dataset_counts']=COUNTS[args.dataset]
                    if not parameter_path.is_file():
                        raise FileNotFoundError('Provide a fixed parameter manifest with --parameters-file: '+str(parameter_path))
                    with parameter_path.open(newline='') as h:rows=list(csv.DictReader(h,delimiter='|'))
                    for q in selected(system,args.queries):
                        if len([r for r in rows if r['query']==f'bi-{q}'])!=10:raise ValueError(f'invalid BI{q} parameters')
                    (run/'parameters.csv').write_bytes(parameter_path.read_bytes())
                if side=='baseline' and system=='neo4j' and args.weighted_preflight:
                    weighted_preflight(engine,rows,files,output)
                measure(engine,args,rows,files,output)
        result=acceptance(args,system,run)
        passed=sum(r['correctness']=='PASS' for r in result)
        print(f'{"PASS" if passed==len(result) else "PARTIAL"} {system}: {passed}/{len(result)} pairs; {run}',flush=True)


if __name__=='__main__':main()
