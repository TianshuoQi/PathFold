import os,sys,pathlib,subprocess,resource,json,gc,time,statistics,math,traceback
resource.setrlimit(resource.RLIMIT_CORE,(0,0))
PACKAGE=pathlib.Path(__file__).parent;R=pathlib.Path(os.environ["REWRITE_RUN_ROOT"]);B=pathlib.Path(os.environ['VALIDATION_OUTPUT']);OLD=PACKAGE
for p in [B,B/'tmp',B/'cache',B/'logs',B/'results']:
 assert p.resolve().is_relative_to(R)
if os.environ.get('FINAL_WORKER')!='1':
 e=dict(os.environ);e.update({k:str(B/'tmp') for k in ['TMPDIR','TMP','TEMP']})
 e.update(FINAL_WORKER='1',PYTHONDONTWRITEBYTECODE='1',XDG_CACHE_HOME=str(B/'cache'),GLOG_log_dir=str(B/'logs'),DEBUG='OFF' if e.get('MODE')=='timing' else 'ON',GLOG_v='0' if e.get('MODE')=='timing' else '1')
 os.execvpe(sys.executable,[sys.executable,'-B',__file__,*sys.argv[1:]],e)
sys.path.insert(0,str(OLD));from common import prepared,CONFIG,canonical,equal,F,H,D
from checks import assert_index_read
from runtime_check import verify_runtime
verify_runtime()
from neug.database import Database
version=os.environ.get('VERSION','sf1-final');mode=os.environ.get('MODE','plans')
cases=[x for x in CONFIG['cases'] if not sys.argv[1:] or x['id'] in sys.argv[1:] or x['workload'] in sys.argv[1:]]
if mode=='timing':os.sched_setaffinity(0,{int(os.environ['VALIDATION_CPU'])})
for workload in ['bi','finbench','lsqb','hetionet']:
 selected=[x for x in cases if x['workload']==workload]
 if not selected:continue
 os.environ['NEUG_DISABLE_INDEX_REWRITE']='1'
 target=(B/('db' if workload=='bi' else 'db-'+workload)).resolve(strict=True)
 assert target.is_relative_to(B.resolve())
 db=Database(str(B/('db' if workload=='bi' else 'db-'+workload)),mode='w',max_thread_num=1,checkpoint_on_close=workload=='bi');c=db.connect()
 failed=False
 try:
  for case in selected:
   key=case['id'];out=B/'results'/(version+'-'+key+'-'+mode+'.json');q,params=prepared(case)
   expected=json.loads((pathlib.Path(os.environ['REWRITE_FIXTURES'])/'references'/(key+'-neo4j.json')).read_text())['rows'];results={'query':q,'parameters':canonical(params)}
   os.environ['NEUG_DISABLE_INDEX_REWRITE']='1';setup_start=time.perf_counter()
   if case['query'] in ['BI2','BI8','BI16']:F.apply_setup(c,F.render(case['query'].lower(),case['parameters']),H.split_cypher_statements)
   if case['query']=='BI13':
    for table,name,kind,props in c.execute('CALL SHOW_INDEXES() RETURN *'):
     if table.upper()=='PERSON' and 'bi13MessageCount' in {s.strip() for s in props.strip('[]').split(',')}:
      list(c.execute('CALL DROP_INDEX('+F.sql_literal(table)+','+F.sql_literal(name)+') RETURN *'))
    sql=(D/'NeuG/queries/index/ldbc-bi/bi13/parameter.cypher').read_text().replace('{}',case['parameters']['endDate'])
    for statement in H.split_cypher_statements(sql):
     if statement.strip():list(c.execute(statement))
   results['setup_seconds']=time.perf_counter()-setup_start
   texts={on:'// '+version+' '+key+' '+str(on)+'\n'+q for on in [False,True]}
   def execute(on):
    os.environ['NEUG_DISABLE_INDEX_REWRITE']='0' if on else '1'
    if on and case.get('rewrite_targets'):os.environ['NEUG_INDEX_REWRITE_ALLOW_TARGETS']=case['rewrite_targets']
    else:os.environ.pop('NEUG_INDEX_REWRITE_ALLOW_TARGETS',None)
    start=time.perf_counter();rows=canonical(list(c.execute(texts[on],parameters=params)));elapsed=(time.perf_counter()-start)*1000
    assert equal(rows,expected),(key,on,rows,expected)
    return rows,elapsed
   for on in [False,True]:
    saved=os.dup(2)
    try:
     with (B/'logs'/(version+'-'+key+'-'+mode+'-'+str(on)+'.stderr')).open('w') as f:
      os.dup2(f.fileno(),2);rows,elapsed=execute(on)
    finally:os.dup2(saved,2);os.close(saved)
    results[str(on)]={'cold_ms':elapsed,'rows':rows}
   if mode=='plans':
    log=(B/'logs'/(version+'-'+key+'-plans-True.stderr')).read_text()
    results['physical_index_reads']=assert_index_read(log,list(c.execute('CALL SHOW_INDEXES() RETURN *')),case['query'])
   if mode=='timing':
    warm_start=time.perf_counter();warm_count=0;pilot={}
    while warm_count<2 or time.perf_counter()-warm_start<.1:
     for on in [False,True]:pilot[on]=execute(on)[1]
     warm_count+=1
    batch=min(1000,max(1,math.ceil(50/max(.001,max(pilot.values())))))
    samples={False:[],True:[]}
    pairs=3 if max(pilot.values())>=5000 else 21
    for i in range(pairs):
     for on in ([False,True] if i%2==0 else [True,False]):
      times=[execute(on)[1] for _ in range(batch)];samples[on].append(sum(times)/batch)
    results.update(timings={str(on):v for on,v in samples.items()},speedup=statistics.median(samples[False])/statistics.median(samples[True]),batch=batch,batch_policy='slower_side_50ms',warmup_pairs=warm_count,pairs=pairs,round_size=pairs//3)
   out.write_text(json.dumps(results,indent=2)+'\n');print(mode,key,results.get('speedup'),flush=True)
 except BaseException:
  traceback.print_exc()
  sys.stderr.flush()
  # Record the failed assertion before interpreter finalization can obscure it.
  (B/'results'/(version+'-'+key+'-'+mode+'-failure.json')).write_text(json.dumps({'case':key,'phase':mode,'error':traceback.format_exc()}))
  failed=True
 finally:
  c.close();db._connections.clear();c=None;gc.collect();db.close();del db;gc.collect()
 # Exit only after closing, so the database lock does not outlive a failed case.
 if failed:os._exit(2)
os._exit(0)
