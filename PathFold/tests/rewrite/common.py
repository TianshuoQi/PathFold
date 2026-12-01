import pathlib,os,json,datetime,re,importlib.util,sys,hashlib,math
B=pathlib.Path(__file__).parent;R=B.parent;D=pathlib.Path(os.environ['REWRITE_DOCS']);CONFIG=json.loads((B/'inputs/config.json').read_text())
def module(name,path):
 spec=importlib.util.spec_from_file_location(name,path);m=importlib.util.module_from_spec(spec);sys.modules[name]=m;spec.loader.exec_module(m);return m
H=module('run_workload_sf1',D/'NeuG/scripts/benchmark/run_workload.py')
F=module('render_nodes_sf1',D/'NeuG/scripts/benchmark/render_bi_node_indexes.py')
def parameters(case,engine):
 p=case['parameters'].copy()
 if case['workload']=='bi':
  for key in ['date','startDate','endDate','dateA','dateB']:
   if key in p:p[key]=datetime.datetime.fromisoformat(p[key]).replace(tzinfo=datetime.timezone.utc if engine=='neo4j' else None)
 if case['workload']=='finbench' and engine=='neug':
  for key in ['start_time','end_time']:p[key]=datetime.datetime.fromtimestamp(p[key]/1000,datetime.timezone.utc).replace(tzinfo=None)
 return p

def prepared(case):
 q=case['query'];p=case['parameters'];text=case['neug_template']
 if case['workload']=='bi':
  if q in ['BI2','BI8','BI16']:return F.render(q.lower(),p)['query'],{}
  if q=='BI12':return text,parameters(case,'neug')
  text=H.fill_template(H.WORKLOADS['bi-sf1'],str(pathlib.Path(case['neug_source']).parent.name)+'/'+pathlib.Path(case['neug_source']).name,text,p)
 ps=parameters(case,'neug');needed=set(re.findall(r'\$([A-Za-z_]\w*)',text));return text,{k:v for k,v in ps.items() if k in needed}

def canonical(value):
 if hasattr(value,'to_native'):value=value.to_native()
 if isinstance(value,datetime.datetime):return value.replace(tzinfo=None).isoformat()
 if isinstance(value,dict):return {k:canonical(v) for k,v in value.items()}
 if isinstance(value,(list,tuple)):return [canonical(v) for v in value]
 return value

from checks import equal

def write(path,value):path.write_text(json.dumps(canonical(value),ensure_ascii=False,default=str,indent=2)+'\n')
