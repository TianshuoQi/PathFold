"""Separate approximation error, model ranking error and space-model exclusion."""
import argparse
from fractions import Fraction as F
import json
from pathlib import Path

from .history import read, save, sha, write_csv


def weighted_cost(decision):
    return sum(F(q['frequency']) * F(q['cost']) for q in decision['query_plans'])


def diagnose(experiment, output):
    experiment, output = Path(experiment).resolve(), Path(output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    session = read(experiment/'session.json'); measured = read(experiment/'results.json')['rows']
    requests = read(experiment/'requests.json'); by_shared = {q['shared_query_id']: q for q in requests}
    base = read(experiment/'automatic/selection/0/plan-exact/selection.json')
    baseline_cost = weighted_cost(base)
    results = {(r['budget_bytes'], r['pool'], r['method']): r for r in measured}
    records, per_query, files = [], [], [experiment/'results.json', experiment/'requests.json']
    for budget in session['budgets_bytes']:
        decisions = {}
        for pool, method in [('automatic', 'plan-approx'), ('automatic', 'plan-exact'), ('manual', 'plan-exact')]:
            path = experiment/pool/'selection'/str(budget)/method/'selection.json'
            decisions[pool, method] = read(path); files.append(path)
        greedy, exact, manual = (decisions[k] for k in [('automatic','plan-approx'),('automatic','plan-exact'),('manual','plan-exact')])
        assert exact['optimal_for_supplied_plans'] and exact['certificate']['strict_improvement_status'] == 'INFEASIBLE'
        ga, ge, gm = (F(d['objective']) for d in (greedy, exact, manual))
        ca, ce, cm = (weighted_cost(d) for d in (greedy, exact, manual))
        assert ca + ga == ce + ge == cm + gm == baseline_cost
        row = {'budget_bytes': budget, 'automatic_approx_cost': str(ca), 'automatic_optimal_cost': str(ce),
               'manual_optimal_cost': str(cm), 'approximation_cost_gap': str(ca-ce),
               'approximation_gain_ratio_to_OPT': str(ga/ge) if ge else None,
               'approximation_reaches_model_OPT': ca == ce,
               'automatic_model_cost_better_than_manual': ca <= cm,
               'approx_actual_speedup': results[budget,'automatic','plan-approx']['speedup'],
               'exact_actual_speedup': results[budget,'automatic','plan-exact']['speedup'],
               'manual_actual_speedup': results[budget,'manual','plan-exact']['speedup'],
               'selected_estimated_bytes': exact['size_bytes'],
               'selected_actual_bytes': results[budget,'automatic','plan-exact']['actual_storage_bytes']}
        records.append(row)
        if budget not in (268435456, 315432984, session['nonbinding_budget_bytes']):
            continue
        estimates = {pool: {q['query']:q for q in decisions[pool,'plan-exact']['query_plans']} for pool in ('automatic','manual')}
        timings = {}
        for pool in estimates:
            path = experiment/'measurements'/results[budget,pool,'plan-exact']['policy_id']/'measurements.json'
            timings[pool] = read(path);files.append(path)
        for qid, request in by_shared.items():
            a,m = (estimates[p][qid] for p in ('automatic','manual'))
            at,mt = (F(timings[p][request['id']]['selected_seconds']) for p in ('automatic','manual'))
            per_query.append({'budget_bytes':budget,'query':qid,'template':request['template_id'],
                'frequency':request['weight'],'auto_estimated_cost':a['cost'],'manual_estimated_cost':m['cost'],
                'auto_seconds':float(at),'manual_seconds':float(mt),'weighted_extra_seconds':str((at-mt)*F(request['weight'])),
                'automatic_model_not_worse':F(a['cost'])<=F(m['cost']), 'automatic_observed_slower':at>mt})
    baseline_result = results[0,'automatic','plan-exact']
    path = experiment/'measurements'/baseline_result['policy_id']/'measurements.json'
    observations = read(path);files.append(path)
    real_total = sum(F(r['weight'])*F(observations[r['id']]['baseline_seconds']) for r in requests)
    importance = []
    for q in base['query_plans']:
        request = by_shared[q['query']]; latency = F(observations[request['id']]['baseline_seconds'])
        importance.append({'query':q['query'],'template':request['template_id'], 'model_cost':q['cost'],
            'actual_seconds':float(latency),'model_baseline_weight_percent':float(F(q['frequency'])*F(q['cost'])/baseline_cost*100),
            'actual_baseline_weight_percent':float(F(q['frequency'])*latency/real_total*100)})
    # Named relation files are attributable; shared catalog metadata is left
    # separate, not falsely charged entirely to one candidate.
    space = []
    model_path = experiment/'automatic/problem.json'; files.append(model_path)
    model = read(model_path); sizes = {c['id']:c['size_bytes'] for c in model['candidates']}
    for budget in (268435456,315432984):
        path = experiment/'measurements'/results[budget,'automatic','plan-exact']['policy_id']/'actual-storage.json'
        allocated = read(path)['allocation_growth']['file_growth_bytes'];files.append(path)
        for cid in ('I-6426097433d32abc-native','I-4b078618a2c95565-native','I-a0ab0ec84442e8f0-native'):
            matched = {name:value for name,value in allocated.items() if cid.removeprefix('I-') in name}
            if matched:
                space.append({'budget_bytes':budget,'candidate':cid,'estimated_bytes':sizes[cid],
                    'attributed_allocated_bytes':sum(matched.values()),'shared_catalog_metadata_excluded':True,'files':matched})
    attribution = []
    for budget in sorted({r['budget_bytes'] for r in per_query}):
        rows = [r for r in per_query if r['budget_bytes'] == budget]
        excess = sum(F(r['weighted_extra_seconds']) for r in rows)
        bi17 = sum(F(r['weighted_extra_seconds']) for r in rows if r['template'] == 'bi17')
        attribution.append({'budget_bytes': budget, 'automatic_minus_manual_weighted_seconds': str(excess),
                            'bi17_weighted_extra_seconds': str(bi17),
                            'bi17_share_of_net_excess_percent': float(bi17/excess*100) if excess else None})
    unit_path = experiment/'subset-audit/report.json'; units = []
    if unit_path.exists():
        files.append(unit_path)
        for budget in sorted({r['budget_bytes'] for r in per_query}):
            auto = set(read(experiment/'automatic/selection'/str(budget)/'plan-exact/selection.json')['selected'])
            manual = set(read(experiment/'manual/selection'/str(budget)/'plan-exact/selection.json')['selected'])
            for unit in read(unit_path)['units']:
                units.append({'budget_bytes': budget, 'manual_unit': unit['manual_id'],
                    'selected_in_manual_pool': unit['manual_id'] in manual,
                    'direct_counterpart_ids': unit['automatic_ids'],
                    'direct_counterparts_selected_in_automatic_pool': sorted(auto & set(unit['automatic_ids'])),
                    'scope': 'Direct unit mapping only; alternative candidates and full query plans can provide the same computation.'})
    report = {'status':'completed','source_experiment':str(experiment),
        'scope':'Original completed campaign; no timing or model inputs changed',
        'budgets':records,'baseline_importance':importance,'query_comparisons':per_query,'space_examples':space,
        'excess_time_attribution':attribution, 'manual_unit_comparisons':units,
        'input_sha256':{str(p):sha(p) for p in files}}
    save(output/'report.json',report);write_csv(output/'budget-diagnosis.csv',records)
    write_csv(output/'query-diagnosis.csv',per_query);write_csv(output/'baseline-importance.csv',importance)
    write_csv(output/'manual-unit-comparisons.csv',units)
    print({'exact_model_matches':sum(r['approximation_reaches_model_OPT'] for r in records),'budgets':len(records)},flush=True)
    return report


def root_ablation(experiment, output):
    """One post-hoc build/query ablation; it never enters selection costs."""
    from myscripts import measure_index_runtime as runtime
    from myscripts.measure_frozen_index_policy import runner_job, read_snapshot
    from myscripts.index_runtime_workload import bind_query_parameters
    from .ldbc_embedding_execution import signature
    experiment,output=Path(experiment).resolve(),Path(output).resolve()
    folder=output/'add-root-forum-ablation'
    if folder.exists():raise ValueError('Refuse to repeat an ablation')
    folder.mkdir(parents=True)
    session=read(experiment/'session.json');rows=read(experiment/'results.json')['rows']
    result=next(r for r in rows if r['pool']=='automatic' and r['method']=='plan-exact' and r['budget_bytes']==315432984)
    measured=experiment/'measurements'/result['policy_id']
    policy=read(result['policy']);reference=Path(read(measured/'deployment-adoption.json')['sandbox'])
    if read_snapshot(reference)!=read(measured/'measurement-state.json')['sandbox_snapshot']:raise ValueError('Reference changed')
    base=next(r for r in rows if r['pool']=='automatic' and r['method']=='plan-exact' and r['budget_bytes']==0)
    base_dir=experiment/'measurements'/base['policy_id'];base_db=Path(read(base_dir/'deployment-adoption.json')['sandbox'])
    originals={str(p):runtime.snapshot(p) for p in (reference,base_db,Path(session['database']))}
    runner=Path('build/examples/cpp/benchmark_index_queries').resolve();guard=runtime.EngineGuard(runner)
    if guard.digest!=session['engine_fingerprint']:raise ValueError('Engine changed')
    cid='I-ff39a1243c6ce60d-native';selected=set(policy['selected'])|{cid}
    problem=read(experiment/'automatic/problem.json');query=next(q for q in problem['queries'] if q['id'].startswith('bi17-'))
    best=min((p for p in query['plans'] if set(p['requires'])<=selected),key=lambda p:(F(p['cost']),p['id']))
    prepared=json.loads((experiment.parent/'native-estimates/prepared.json').read_text())
    proposal=next(p for p in prepared['pending_plans'] if p['id']==best['id']);component,=proposal['evidence']['components']
    text=next(j['cypher'] for j in prepared['jobs'] if j['id']==component['job_id']);del prepared
    request=next(r for r in policy['requests'] if r['shared_query_id']==query['id'])
    instance=read(Path(session['source'])/'full-pool-benchmark-v1/reuse-eta-audit/parameter-instances.json')[request['id']]
    text=bind_query_parameters(text,instance['parameter_spec'],instance['parameters'])
    oldprep=read(experiment.parent/'manual-embedding-verification/execution/preparation.json')
    commands=oldprep['native_builds'][cid]['commands']
    report={'status':'running','post_hoc_ablation':True,'selection_input':False,'warmup':0,'runs':1,
            'added':cid,'selected':sorted(selected),'new_plan':best,'new_query':text,
            'estimated_bytes':str(sum(F(c['size_bytes']) for c in problem['candidates'] if c['id'] in selected)),
            'budget_bytes':315432984,'original_policy':result['policy'],'original_bi17_seconds':read(measured/'measurements.json')[request['id']]['selected_seconds']}
    save(folder/'report.json',report)
    db=folder/'db';runtime.clone_owned_database(reference,db,'post-hoc space/plan diagnosis only')
    def run(stem,queries=(),commands=()):
        raw=runtime.run_batch(runner,db,list(queries),folder,stem,commands=commands,runs=1,warmup=0,max_rows=100000,timeout=600,guard=guard)
        save(folder/(stem+'-result.json'),raw)
        if raw.get('complete') is not True or raw.get('process_status')!=0:raise ValueError('Incomplete ablation')
        return raw
    try:
        run('normalize',commands=['RETURN 1']);before=runtime.allocation_snapshot(db)
        run('build',commands=commands);run('checkpoint',commands=['RETURN 1']);after=runtime.allocation_snapshot(db)
        total=runtime.allocation_growth(runtime.allocation_snapshot(base_db),after);increment=runtime.allocation_growth(before,after)
        save(folder/'allocation.json',{'before':before,'after':after,'increment':increment,'versus_baseline':total})
        report.update(actual_bytes=total['allocated_file_growth_bytes'],added_actual_bytes=increment['allocated_file_growth_bytes'])
        baseline_columns = None
        for path in base_dir.glob('baseline-*-output.json'):
            for value in read(path).get('queries', []):
                if value.get('id') == request['id']:
                    baseline_columns = value['columns']
        if baseline_columns is None:raise ValueError('Baseline output columns missing')
        amended = dict(request, selected=dict(request['selected'], cypher=text))
        job=runner_job(amended,'selected',columns=baseline_columns)
        report['new_query']=job['cypher']
        raw=run('bi17-once',queries=[job]);sig=signature(raw,request['id'])
        expected=read(base_dir/'measurements.json')[request['id']]['baseline_signature']
        row=raw['queries'][0];sample=row['samples'][0]
        good=[sample['row_count'],sample['result_sha256'],sample['schema_sha256']]==expected
        report.update(status='completed' if good else 'result_mismatch',result_matches_baseline=good,
                      result_signature=sig,seconds=float(F(str(sample['elapsed_ms']))/1000),sample=sample)
    finally:
        guard.verify(full=True)
        report['original_resources_unchanged']=all(runtime.snapshot(Path(p))==s for p,s in originals.items())
        report['engine_unchanged']=True;save(folder/'report.json',report)
    print({k:report[k] for k in ('status','actual_bytes','estimated_bytes','seconds','result_matches_baseline')},flush=True)


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--experiment',type=Path,required=True)
    p.add_argument('--output',type=Path,required=True);p.add_argument('--ablate-root',action='store_true');args=p.parse_args()
    diagnose(args.experiment,args.output)
    if args.ablate_root:root_ablation(args.experiment,args.output)


if __name__=='__main__':main()
