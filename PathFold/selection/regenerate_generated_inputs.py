"""Regenerate complete plan texts without a database, planner, or rewriter.

The supplied native enumeration, accesses, candidate definitions, storage,
workload and generation limits are fixed. Only prepare_joint_jobs is invoked
with the current generic renderer and the previously bound output contract.
Every old logical Usage witness and required index set must remain represented;
the generic renderer may add physical variants of those same witnesses.
"""
from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import sys
import time

from myscripts.estimate_joint_index_plans import prepare_joint_jobs
from selection.generate_rewrites import read_baseline_binding


REPOSITORY = Path(__file__).resolve().parents[1]


def read(path):
    return json.loads(Path(path).read_text())


def save(path, value):
    Path(path).write_text(json.dumps(value, indent=2, sort_keys=True) + '\n')


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def hashes(paths):
    return {str(Path(p).resolve()): sha(p) for p in paths}


def verify_hashes(expected):
    for path, digest in expected.items():
        if sha(path) != digest:
            raise ValueError('An input or generator changed during regeneration: ' + path)


def compare(old, new):
    old_plans = {p['id']: p for p in old['pending_plans']}
    new_plans = {p['id']: p for p in new['pending_plans']}
    if len(old_plans) != len(old['pending_plans']) or len(new_plans) != len(new['pending_plans']):
        raise ValueError('Duplicate complete-plan identity')
    removed, added = sorted(old_plans.keys() - new_plans.keys()), sorted(new_plans.keys() - old_plans.keys())
    differences, changed = [], []
    old_jobs, new_jobs = ({j['id']: j for j in x['jobs']} for x in (old, new))
    structural_keys = ('query_id', 'requires', 'explicit_views', 'dependency_ids', 'component_query_ids',
                       'query_use_candidate_ids', 'composition', 'usage_ids', 'read_use_count')
    for pid in sorted(old_plans.keys() & new_plans.keys()):
        before, after = old_plans[pid], new_plans[pid]
        for key in structural_keys:
            if before.get(key) != after.get(key):
                differences.append(dict(plan_id=pid, field=key, before=before.get(key), after=after.get(key)))
        if before['evidence'].get('use_indices') != after['evidence'].get('use_indices'):
            differences.append(dict(plan_id=pid, field='evidence.use_indices'))
        old_components, new_components = before['evidence']['components'], after['evidence']['components']
        if ([c.get('owner') for c in old_components] != [c.get('owner') for c in new_components] or
                any('job_id' not in c for c in old_components + new_components)):
            differences.append(dict(plan_id=pid, field='complete_query_components'))
            continue
        old_texts = [old_jobs[c['job_id']]['cypher'] for c in old_components]
        new_texts = [new_jobs[c['job_id']]['cypher'] for c in new_components]
        if old_texts != new_texts:
            changed.append(dict(plan_id=pid, query_id=after['query_id'],
                previous_jobs=[c['job_id'] for c in old_components],
                current_jobs=[c['job_id'] for c in new_components]))
    coverage_keys = ('generation_complete', 'truncated', 'truncation_reasons', 'rejections',
                     'unsupported', 'invalid_input_uses')
    coverage_changes = []
    if set(old['queries']) != set(new['queries']):
        coverage_changes.append(dict(field='query_ids'))
    for qid in sorted(old['queries'].keys() & new['queries'].keys()):
        for key in coverage_keys:
            if old['queries'][qid].get(key) != new['queries'][qid].get(key):
                coverage_changes.append(dict(query_id=qid, field=key,
                    before=old['queries'][qid].get(key), after=new['queries'][qid].get(key)))
    old_counts = Counter(p['query_id'] for p in old_plans.values())
    new_counts = Counter(p['query_id'] for p in new_plans.values())
    def catalogs(plans):
        return {(p['query_id'], tuple(sorted(p['requires']))) for p in plans.values()}
    lost_catalogs = sorted(catalogs(old_plans) - catalogs(new_plans))
    added_catalogs = sorted(catalogs(new_plans) - catalogs(old_plans))
    def logical_witnesses(plans):
        return {json.dumps({key: plan.get(key) for key in structural_keys} | {
                    'use_indices': plan['evidence'].get('use_indices')}, sort_keys=True)
                for plan in plans.values()}
    lost_witnesses = sorted(logical_witnesses(old_plans) - logical_witnesses(new_plans))
    # Physical variants have distinct plan IDs but retain the same proved
    # Usage/read bindings. Identity churn is diagnostic; lost witnesses or
    # lost index catalogs are failures. No old prices are carried forward.
    passed = not (differences or coverage_changes or lost_catalogs or lost_witnesses)
    return dict(status='passed' if passed else 'failed',
        previous_plan_count=len(old_plans), current_plan_count=len(new_plans),
        previous_job_count=len(old_jobs), current_job_count=len(new_jobs),
        previous_per_query_plan_counts=dict(sorted(old_counts.items())),
        current_per_query_plan_counts=dict(sorted(new_counts.items())),
        removed_plan_ids=removed, added_plan_ids=added, structural_changes=differences,
        coverage_changes=coverage_changes, removed_query_catalogs=lost_catalogs,
        added_query_catalogs=added_catalogs, changed_text_plan_count=len(changed), changed_text_plans=changed,
        removed_logical_witnesses=[json.loads(witness) for witness in lost_witnesses],
        physical_variant_growth_allowed=True,
        unchanged_candidate_generation=old.get('candidate_generation') == new.get('candidate_generation'))


def regenerate(source, output):
    source, output = Path(source).resolve(), Path(output).resolve()
    if not source.is_dir() or output.exists() or output.is_relative_to(source):
        raise ValueError('Use a new output directory outside the existing source')
    started = time.monotonic()
    code_before = hashes(p for folder in ('myscripts', 'selection') for p in (REPOSITORY/folder).glob('*.py'))
    required = [source/p for p in ('plans/native-enumeration.json', 'plans/native-accesses.json',
        'plans/native-builds.json', 'plans/prepared.json', 'prepare/schema.yaml',
        'prepare/baseline-binding.json', 'catalog/schema.yaml', 'catalog/statistics.json',
        'catalog/completed.json', 'experiment.json')]
    baseline_manifest = read(source/'prepare/baseline-binding.json')
    required += [Path(baseline_manifest[k]) for k in ('metadata_input', 'metadata_output')]
    optional = ('workload.json', 'prepare/history.json', 'prepare/history-design.json',
        'prepare/history-trace.jsonl', 'prepare/sources.json', 'prepare/statistics.json',
        'plans/budget-admission.json', 'plans/admitted-enumeration.json',
        'enumeration/budget/storage-estimates.json', 'metadata-reserve/problem.json',
        'metadata-reserve/storage-adjustments.json')
    required += [source/p for p in optional if (source/p).is_file()]
    input_hashes = hashes(required)
    enumeration = read(source/'plans/native-enumeration.json')
    accesses = read(source/'plans/native-accesses.json')
    old = read(source/'plans/prepared.json')
    limits = old['limits']
    if set(limits) != {'max_views', 'max_plans', 'max_combinations'}:
        raise ValueError('Unknown original generation limits')
    contracts, binding_evidence = read_baseline_binding(source/'prepare/baseline-binding.json',
        enumeration, source/'prepare/schema.yaml')
    expected_ids = {'baseline:' + q['id'] for q in enumeration['input']['queries']}
    if set(contracts or {}) != expected_ids:
        raise ValueError('Every original query must retain its existing typed output contract')
    if any(contracts[q]['columns'] != old['baseline_plans'][q]['columns'] for q in expected_ids):
        raise ValueError('Original prepared output contracts disagree with their bound provenance')
    output.mkdir(parents=True)
    (output/'plans').mkdir()
    print(json.dumps(dict(event='generation_started', source=str(source), output=str(output),
        candidate_count=len(enumeration['candidates']), use_count=len(enumeration['uses']), limits=limits)), flush=True)
    prepared = prepare_joint_jobs(enumeration, {c['id']: c for c in enumeration['candidates']},
        accesses, baseline_plans=contracts, **limits)
    prepared['baseline_plans'] = contracts
    prepared['baseline_binding_evidence'] = binding_evidence
    prepared['output_contract'] = dict(status='available', column_namespace='wire',
        public_names='restored_from_original_query_wire_contract',
        rewritten_output_types='pending_metadata_planning',
        available_query_ids=sorted(q.removeprefix('baseline:') for q in contracts))
    if any('cost' in p or p.get('baseline') is not None for p in prepared['pending_plans']):
        raise ValueError('Generation unexpectedly supplied execution prices')
    if prepared.get('unpriced_pipeline_proposals') or prepared.get('diagnostic_jobs'):
        raise ValueError('This fresh input pass requires complete independent query plans')
    comparison = compare(old, prepared)
    save(output/'plans/prepared.json', prepared)
    save(output/'comparison.json', comparison)
    if comparison['status'] != 'passed' or not comparison['unchanged_candidate_generation']:
        raise ValueError('Regeneration lost logical witnesses or changed input coverage; inspect comparison.json')

    # Link input metadata only. Old estimates, selections, timings and rewrite
    # reports are deliberately absent from this fresh source wrapper.
    links = {}
    for name in ('prepare', 'catalog', 'enumeration', 'experiment.json', 'workload.json'):
        if (source/name).exists():
            (output/name).symlink_to(source/name, target_is_directory=(source/name).is_dir())
            links[name] = str(source/name)
    for name in ('native-enumeration.json', 'native-accesses.json', 'native-builds.json',
                 'budget-admission.json', 'admitted-enumeration.json'):
        if (source/'plans'/name).exists():
            (output/'plans'/name).symlink_to(source/'plans'/name)
            links['plans/'+name] = str(source/'plans'/name)
    if (source/'metadata-reserve/problem.json').exists():
        (output/'metadata-reserve').mkdir()
        for name in ('problem.json', 'storage-adjustments.json'):
            if (source/'metadata-reserve'/name).exists():
                (output/'metadata-reserve'/name).symlink_to(source/'metadata-reserve'/name)
                links['metadata-reserve/'+name] = str(source/'metadata-reserve'/name)
    loaded = {str(Path(module.__file__).resolve()) for module in list(sys.modules.values())
              if getattr(module, '__file__', None) and str(Path(module.__file__).resolve()) in code_before}
    loaded.add(str(Path(__file__).resolve()))
    implementation_hashes = {p: code_before[p] for p in sorted(loaded)}
    verify_hashes(implementation_hashes)
    verify_hashes(input_hashes)
    archived = {}
    for path in implementation_hashes:
        relative = Path(path).relative_to(REPOSITORY)
        destination = output/'generator-source'/relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(Path(path).read_bytes())
        archived[str(relative)] = sha(destination)
    summary = dict(status='generated_pending_independent_pricing', source=str(source), output=str(output),
        generator='prepare_joint_jobs with current generic render_query',
        source_enumeration_preserved=True, candidate_count=len(enumeration['candidates']),
        usage_count=len(enumeration['uses']), pending_plan_count=len(prepared['pending_plans']),
        job_count=len(prepared['jobs']), original_generation_limits=limits,
        generation_coverage_preserved=True, candidate_storage_and_frequency_preserved=True,
        source_databases_opened=0, external_processes_started=0, implicit_rewrite_searches=0,
        baseline_metadata_reused='typed output contract only; no old costs or query execution',
        query_costs_supplied=False, measured_query_latencies_used=False,
        changed_text_plan_count=comparison['changed_text_plan_count'],
        elapsed_seconds=time.monotonic()-started, input_sha256=input_hashes,
        implementation_sha256=implementation_hashes, archived_implementation_sha256=archived,
        metadata_links=links, artifact_sha256={name: sha(output/name) for name in
            ('plans/prepared.json', 'comparison.json')})
    save(output/'regeneration.json', summary)
    save(output/'plans/generation-summary.json', summary)
    print(json.dumps({k:v for k,v in summary.items() if k not in ('input_sha256','implementation_sha256',
        'archived_implementation_sha256','metadata_links','artifact_sha256')}), flush=True)
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args(argv)

    def no_external_execution(event, arguments):
        if event in {'subprocess.Popen', 'os.system', 'os.posix_spawn', 'pty.spawn', 'socket.connect'}:
            raise RuntimeError('Pure generation cannot execute a database/planner/rewriter process: ' + event)

    sys.addaudithook(no_external_execution)
    regenerate(args.source, args.output)


if __name__ == '__main__':
    main()
