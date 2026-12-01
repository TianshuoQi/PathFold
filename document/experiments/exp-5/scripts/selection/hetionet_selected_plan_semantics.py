"""Expand selected explicit Hetionet witnesses independently of implicit rewriting.

The bound input is captured in a schema-only catalog with no registered FILL
definitions. Every materialized COUNT/bag read is then expanded using its actual
DDL/FILL, and the resulting typed occurrence graph must equal the original.
This development check does not change prices, plans or selected index sets.
"""
import argparse
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import subprocess

import yaml

from .count_graph_semantics import _schema_primary_keys
from .lsqb_count_semantics import NativeVerifier, validate
from .lsqb_selected_plan_semantics import generated_count_state
from .verify_bound_count_semantics import Unproved, require, statement_state, verify_logical


def read(path):
    return json.loads(Path(path).read_text())


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def save(path,value):
    path.parent.mkdir(parents=True,exist_ok=True)
    path.write_text(json.dumps(value,indent=2,sort_keys=True)+'\n')


def run(root):
    root = Path(root).resolve()
    manifest = read(root/'manifest.json')
    source,engine = Path(manifest['source']),Path(manifest['engine'])
    completed = read(root/'selection-complete.json')
    if completed['status']!='passed' or completed['rewrite_costs_used_for_selection'] is not False:
        raise ValueError('Independent generated-plan selection must finish before semantic validation')
    summary = read(completed['summary'])
    selected_sets = {tuple(sorted(row['selected'])) for row in summary}
    enumeration = read(source/'plans/native-enumeration.json')
    prepared = read(source/'plans/prepared.json')
    builds = read(source/'plans/native-builds.json')
    originals = {query['id']:query for query in enumeration['input']['queries']}
    proposals = {plan['id']:plan for plan in prepared['pending_plans']}
    jobs = {job['id']:job for job in prepared['jobs']}
    witnesses,occurrences,inputs,catalogs = {},[],[],set()
    for path in sorted((root/'validation-inputs').glob('*/generated-witnesses.json')):
        implicit_path = path.parent/'implicit-input.json'
        metadata = read(implicit_path)
        selected = tuple(sorted(candidate['id'] for candidate in metadata['candidates']))
        if selected not in selected_sets or selected in catalogs:
            raise ValueError('Witness directory is not one unique selected catalog: '+str(path))
        catalogs.add(selected)
        rows = read(path)
        if {row['query_id'] for row in rows}!=set(originals) or len(rows)!=len(originals):
            raise ValueError('Witness directory does not cover each original query exactly once')
        inputs.extend((path,implicit_path))
        for row in rows:
            if not row['generated_witnesses'] and not row['baseline_also_optimal']:
                raise ValueError('Selected catalog lacks a generated or baseline witness')
            for witness in row['generated_witnesses']:
                pid = witness['plan_id']
                plan = proposals[pid]
                require(plan['query_id']==row['query_id'] and witness['requires']==plan['requires'],
                        'Selected witness owner or dependencies changed')
                require(set(plan['requires'])<=set(selected),'Witness reads outside selected catalog')
                components = plan['evidence']['components']
                require(len(components)==1,'Selected witness is not a complete independent query')
                job = jobs[components[0]['job_id']]
                require(witness['query']==job,'Selected witness text differs from generated plan')
                current = dict(query_id=row['query_id'],plan_id=pid,requires=plan['requires'],query=job,
                               use_indices=plan['evidence']['use_indices'])
                require(pid not in witnesses or witnesses[pid]==current,'Ambiguous repeated witness identity')
                witnesses[pid] = current
                occurrences.append(dict(catalog=path.parent.name,query_id=row['query_id'],plan_id=pid))
    if catalogs!=selected_sets:
        raise ValueError('Some selected index sets lack explicit-witness inputs')
    output = root/'validation/selected-generated-plans'
    if output.exists():
        raise ValueError('Preserve previous proof artifacts; choose a fresh validation root')
    output.mkdir(parents=True)
    query_jobs = [dict(id='baseline:'+qid,cypher=query['cypher'],parameter_types=query.get('parameter_types',{}))
                  for qid,query in sorted(originals.items())]
    query_jobs += [dict(witness['query'],id=pid) for pid,witness in sorted(witnesses.items())]
    request = dict(stats_path=str(source/'catalog/statistics.json'),candidates=[],queries=query_jobs)
    save(output/'input.json',request)
    env = {**os.environ,'LD_LIBRARY_PATH':str(engine),'NEUG_DISABLE_INDEX_REWRITE':'0'}
    env.pop('NEUG_INDEX_REWRITE_ALLOW_TARGETS',None)
    with (output/'probe.log').open('w') as log:
        subprocess.run([str(engine/'check_index_rewrites'),'--compile-only','--schema',
            str(source/'catalog/schema.yaml'),'--input',str(output/'input.json'),
            '--output',str(output/'result.json')],env=env,stdout=log,stderr=subprocess.STDOUT,
            timeout=600,check=True)
    raw = read(output/'result.json')
    require(raw.get('complete') is True and raw.get('catalog_candidate_ids')==[],
            'Explicit query capture did not use an empty FILL catalog')
    require(all(raw.get(key) is False for key in ('opens_database','executes_queries','executes_fills')),
            'Bound proof unexpectedly executed database work')
    require([row['id'] for row in raw['queries']]==[job['id'] for job in query_jobs],
            'Bound capture does not cover the exact input sequence')
    records = {row['id']:row for row in raw['queries']}
    for row in raw['queries']:
        trace = row.get('bound_rewrite_trace',{})
        require(row.get('planned') and row.get('output_contract_preserved') and
            trace.get('version')==1 and not trace.get('capture_error') and not trace.get('steps') and
            trace.get('before')==trace.get('after'),'Explicit query changed during capture: '+row['id'])
        require(not row['index_rewrite_search']['compared'] and not row['index_rewrite_search']['alternatives'],
                'Explicit witness unexpectedly used implicit rewrite search')
    candidates = {candidate['id']:candidate for candidate in enumeration['candidates']}
    required = {cid for witness in witnesses.values() for cid in witness['requires']}
    schema = yaml.safe_load((source/'prepare/schema.yaml').read_text())
    primary = _schema_primary_keys(enumeration)
    definitions = {cid:validate(candidates[cid],builds[cid],primary,schema) for cid in sorted(required)}
    verifier = NativeVerifier(definitions,schema)
    rows = []
    for pid,witness in sorted(witnesses.items()):
        original = records['baseline:'+witness['query_id']]
        actual = records[pid]
        proof = dict(query_id=witness['query_id'],plan_id=pid,requires=witness['requires'])
        try:
            require(actual['columns']==original['columns'],'Generated output contract differs')
            baseline = statement_state(original['bound_rewrite_trace']['before'])
            require(baseline['aggregate']['kind']=='count' and not baseline['predicates'],
                    'Original query is outside mandatory predicate-free global COUNT scope')
            state,normalizations = generated_count_state(actual['bound_rewrite_trace']['before'])
            expansion = verifier.prove_state(state,verifier.canonical_graph(baseline['graph']))
            used = set(expansion['factor_counts']) | {row['candidate_id'] for row in
                expansion['bag_expansions']+expansion['boolean_presence_expansions']}
            require(used<=set(witness['requires']),'Generated query uses an undeclared carrier')
            proof.update(status='bound_semantics_proved',expansion=expansion,
                checked_normalizations=normalizations,
                arithmetic_scope='nonnegative bag counts with representable INT64 intermediates',
                materialization_scope='complete actual DDL/FILL and correctly maintained contents')
            try:
                physical = verify_logical(actual['structured_logical_plan'],state,verifier)
            except Unproved as error:
                physical = dict(status='not_proved',reason=str(error))
            proof['physical_plan'] = physical
        except (Unproved,KeyError,TypeError,IndexError) as error:
            proof.update(status='not_proved',reason=str(error))
        save(output/(pid+'.json'),proof)
        rows.append(dict(plan_id=pid,query_id=witness['query_id'],status=proof['status'],reason=proof.get('reason'),
            physical_plan_status=proof.get('physical_plan',{}).get('status'),
            proof=pid+'.json',proof_sha256=sha(output/(pid+'.json'))))
    save(output/'witnesses.json',dict(witnesses=witnesses,selected_catalog_occurrences=occurrences))
    paths = inputs+[root/'manifest.json',root/'selection-complete.json',Path(completed['summary']),
        source/'plans/native-enumeration.json',source/'plans/native-builds.json',source/'plans/prepared.json',
        source/'prepare/schema.yaml',source/'catalog/schema.yaml',source/'catalog/statistics.json',
        output/'input.json',output/'result.json',engine/'check_index_rewrites',engine/'libneug.so',Path(__file__),
        Path(__file__).with_name('lsqb_count_semantics.py'),Path(__file__).with_name('count_graph_semantics.py'),
        Path(__file__).with_name('verify_bound_count_semantics.py'),Path(__file__).with_name('lsqb_selected_plan_semantics.py')]
    passed = all(row['status']=='bound_semantics_proved' for row in rows)
    result = dict(status='passed' if passed else 'failed',selected_catalogs=len(catalogs),
        method_budget_cases=len(summary),original_query_count=len(originals),
        distinct_selected_generated_witnesses=len(rows),selected_generated_witness_occurrences=len(occurrences),
        status_counts=dict(Counter(row['status'] for row in rows)),
        physical_status_counts=dict(Counter(row['physical_plan_status'] for row in rows)),
        scope='Every minimum-cost explicit generated witness exported for the selected catalogs; baseline fallbacks unchanged',
        implicit_rewrite_searches=0,source_database_opens=0,executes_queries=False,
        used_for_selection=False,selection_model_modified=False,rows=rows,
        evidence_sha256={str(path):sha(path) for path in paths})
    save(output/'summary.json',result)
    print(json.dumps({key:value for key,value in result.items() if key not in ('rows','evidence_sha256')}))
    if not passed:
        raise ValueError('Some selected explicit generated witnesses lack independent bound semantics proof')
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root',type=Path,required=True)
    args = parser.parse_args(argv)
    run(args.root)


if __name__=='__main__':
    main()
