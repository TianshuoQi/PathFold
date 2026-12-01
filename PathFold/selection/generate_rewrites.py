"""Generate complete native query rewrites, optionally after budget admission.

This separates generation coverage from cost coverage. All plans remain
pending until metadata planning and complete-request pricing have succeeded.
Optional space estimates do not supply query execution costs or manual plans.
"""
import argparse
import gc
import hashlib
import json
import os
import time
from pathlib import Path

import yaml

from myscripts.enumerate_bi_history import read_json, write_json, validate_candidate_parameter_independence
from myscripts.estimate_joint_index_plans import (MAX_WORKERS, QUERY_WORKERS, parallel_workers,
                                                  prepare_joint_jobs)
from myscripts.index_native_materialization import native_realizations
from myscripts.index_cross_query_count_reuse import augment_count_reuse
from .check_automatic_rewrites import DEFAULT_PROBE, check, require_automatic_witnesses


def file_sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def read_baseline_binding(path, enumeration, schema_path=None):
    """Load columns from a metadata probe, retaining its exact original inputs.

    The manifest names the probe's input/output JSON and their hashes. Merely
    supplying columns under a baseline ID is insufficient: the bound Cypher
    and parameter types must match the current original query.
    """
    if path is None:
        return None, None
    path = Path(path).resolve()
    manifest = read_json(path)
    sources = {}
    for key in ('metadata_input', 'metadata_output'):
        source = Path(manifest[key])
        source = source if source.is_absolute() else path.parent / source
        source = source.resolve()
        expected = manifest.get('input_sha256', {}).get(str(source))
        if not expected or expected != file_sha256(source):
            raise ValueError('Baseline metadata provenance hash mismatch: ' + str(source))
        sources[key] = source
    probe, results = (read_json(sources[key]) for key in ('metadata_input', 'metadata_output'))
    if results.get('executes_queries') is not False:
        raise ValueError('Baseline columns require a metadata-only planning result')
    if schema_path is not None:
        source_schema = Path(probe.get('schema', '')).resolve()
        declared = manifest.get('input_sha256', {}).get(str(source_schema))
        if (not source_schema.is_file() or declared != file_sha256(source_schema)
                or declared != file_sha256(schema_path)):
            raise ValueError('Baseline metadata schema differs from rewrite schema')
    originals = {'baseline:' + q['id']: q for q in enumeration['input']['queries']}

    def indexed(rows):
        found = {}
        for row in rows:
            if row['id'] in found:
                raise ValueError('Duplicate baseline metadata query ID: ' + row['id'])
            found[row['id']] = row
        return found

    inputs, outputs = indexed(probe['queries']), indexed(results['queries'])
    plans = {}
    for identifier, query in originals.items():
        original, result = inputs.get(identifier), outputs.get(identifier)
        if original is None or result is None or result.get('ok') is not True:
            continue
        if (original.get('cypher') != query['cypher'] or
                original.get('parameter_types', {}) != query.get('parameter_types', {})):
            raise ValueError('Baseline metadata was bound for a different original query: ' + identifier)
        # Binder display strings are not always public wire names: unaliased
        # expressions can expose an internal unique name on execution. Only
        # the probe's explicit GResultSchema contract can restore those names.
        if 'wire_columns' not in result:
            continue
        if (original.get('wire_columns') is not True or
                result.get('wire_column_source') != 'GResultSchema_alias_contract'):
            raise ValueError('Baseline wire columns lack the execution alias contract: ' + identifier)
        columns = result['wire_columns']
        if (not isinstance(columns, list) or not columns or any(
                not isinstance(c, dict) or not isinstance(c.get('name'), str) or
                not c['name'] or not isinstance(c.get('type'), str) or not c['type'] for c in columns)):
            raise ValueError('Baseline metadata lacks typed output columns: ' + identifier)
        # Never pass probe costs as workload prices. This entry point consumes
        # only the original output contract and remains entirely unpriced.
        plans[identifier] = {'id': identifier, 'ok': True, 'columns': columns,
                             'logical_columns': result.get('columns'),
                             'column_namespace': 'wire',
                             'wire_column_source': result['wire_column_source'],
                             'cypher': query['cypher'],
                             'parameter_types': query.get('parameter_types', {}),
                             'query_sha256': hashlib.sha256(query['cypher'].encode()).hexdigest()}
    evidence = {'manifest': str(path), 'metadata_input': str(sources['metadata_input']),
                'metadata_output': str(sources['metadata_output']),
                'column_namespace': 'wire',
                'wire_column_source': 'GResultSchema_alias_contract',
                'executes_queries': False,
                'input_sha256': {str(source): file_sha256(source) for source in (path, *sources.values())}}
    return plans, evidence


def generate(enumeration_path, schema_path, output, *, max_views=None,
             max_plans=65536, max_combinations=131072, baseline_plans=None,
             budget_bytes=None, storage_estimates=None,
             rewrite_probe=DEFAULT_PROBE, rewrite_timeout=60,
             verify_automatic_rewrites=False, online_commands=None):
    enumeration_path, schema_path, output = map(lambda p: Path(p).resolve(),
                                               (enumeration_path, schema_path, output))
    if output.exists():
        raise ValueError('Use a new complete-rewrite generation directory')
    enumeration = read_json(enumeration_path, share_references=True)
    validate_candidate_parameter_independence(enumeration)
    output.mkdir(parents=True)
    rewrite_readiness = {'status': 'not_run', 'purpose': 'optional_development_validation'}
    rewrite_report_path = None
    if verify_automatic_rewrites:
        rewrite_report_path = str(output / 'automatic-rewrites/report.json')
        rewrite_report = check(enumeration_path, schema_path, output / 'automatic-rewrites',
                               probe=rewrite_probe, timeout=rewrite_timeout)
        try:
            rewrite_readiness = require_automatic_witnesses(rewrite_report)
        except ValueError:
            write_json(output / 'generation-summary.json', {
                'status': 'blocked_missing_implicit_rewrite_witness',
                'candidate_count': len(enumeration['candidates']),
                'automatic_witness_count': rewrite_report['automatic_witness_count'],
                'automatic_rewrite_report': rewrite_report_path,
                'executes_database_queries': False,
                'input_sha256': {str(p): file_sha256(p) for p in (enumeration_path, schema_path)}})
            raise
    baseline_records, binding_evidence = read_baseline_binding(baseline_plans, enumeration, schema_path)
    admission = None
    if budget_bytes is not None:
        from .budget import admit
        admission_started = time.perf_counter()
        enumeration, admission = admit(enumeration, storage_estimates or {}, budget_bytes)
        admission_seconds = time.perf_counter() - admission_started
    schema = yaml.safe_load(schema_path.read_text())
    primary = {n['type_name']: n['primary_keys'][0] for n in schema['schema']['vertex_types']
               if len(n.get('primary_keys', [])) == 1}
    # Core rewrite-plan generation: admitted candidates -> complete rewritten
    # plans. Timed on its own; validation gates and artifact I/O are excluded.
    # Objects alive before this point are only read; keep the cyclic
    # collector from rescanning them on every full collection.
    gc.freeze()
    core = [time.perf_counter()]
    native, accesses, builds, rejected = native_realizations(enumeration, primary)
    core.append(time.perf_counter())
    native = augment_count_reuse(native, builds, schema=schema, max_states=max_combinations,
                                 max_added_usages=max_plans, max_physical_views=max_views)
    core.append(time.perf_counter())
    candidates = {c['id']: c for c in native['candidates']}
    views = max(1, len(candidates)) if max_views is None else max_views
    prepared = prepare_joint_jobs(native, candidates, accesses, max_views=views,
                                  max_plans=max_plans, max_combinations=max_combinations,
                                  baseline_plans=baseline_records,
                                  **({'online_commands': online_commands} if online_commands is not None else {}))
    core.append(time.perf_counter())
    gc.unfreeze()
    core_timing = {
        'scope': 'admitted candidates to complete rewritten plans: native access realization, '
                 'count-reuse usages, plan composition and whole-query rendering; '
                 'excludes budget admission, validation gates and artifact I/O',
        'seconds': {'native_realizations': core[1] - core[0], 'count_reuse': core[2] - core[1],
                    'plan_composition_and_rendering': core[3] - core[2]},
        'total_seconds': core[3] - core[0],
        'budget_admission_seconds': admission_seconds if budget_bytes is not None else None,
        'query_workers': min(parallel_workers(None, len(enumeration['input']['queries'])), QUERY_WORKERS),
        'render_workers': min(os.cpu_count() or 1, MAX_WORKERS),
        'cpu_count': os.cpu_count(), 'plan_count': len(prepared['pending_plans'])}
    required = sorted(q['id'] for q in enumeration['input']['queries'])
    available = sorted(key.removeprefix('baseline:') for key in (baseline_records or {}))
    missing = sorted(set(required) - set(available))
    changed = {record['owner'] for record in prepared['job_records'].values()}
    changed.update(plan['query_id'] for plan in prepared['unpriced_pipeline_proposals'])
    missing_changed = sorted(changed - set(available))
    output_contract = {'status': 'available' if not missing else 'pending_baseline_wire_metadata',
                       'column_namespace': 'wire',
                       'available_query_ids': available, 'missing_query_ids': missing,
                       'generated_query_ids': sorted(changed),
                       'generated_queries_missing_contract': missing_changed,
                       'unchanged_fallback_queries_missing_contract': sorted(set(missing) - changed),
                       'public_names': 'preserved_for_queries_with_baseline_wire_metadata',
                       'rewritten_output_types': 'pending_metadata_planning'}
    if baseline_records and missing and not missing_changed:
        output_contract['status'] = 'available_for_generated_queries'
    prepared['baseline_plans'] = baseline_records or {}
    prepared['baseline_binding_evidence'] = binding_evidence
    prepared['output_contract'] = output_contract
    # There is no query-cost oracle here. Even a baseline-only query
    # has no invented numeric cost or price-completeness claim.
    if any('cost' in plan or plan.get('baseline') is not None for plan in prepared['pending_plans']):
        raise ValueError('Semantic generation unexpectedly produced numeric costs')
    if admission is not None:
        write_json(output / 'budget-admission.json', admission)
        write_json(output / 'admitted-enumeration.json', enumeration)
    write_json(output / 'native-enumeration.json', native)
    write_json(output / 'native-accesses.json', accesses)
    write_json(output / 'native-builds.json', builds)
    write_json(output / 'prepared.json', prepared)
    # Wall times only; deliberately outside every hashed artifact.
    write_json(output / 'core-timing.json', core_timing)
    summary = {'status': 'generated_pending_planning_and_pricing',
               'candidate_count': len(candidates), 'usage_count': len(native.get('uses', [])),
               'job_count': len(prepared['jobs']), 'pending_plan_count': len(prepared['pending_plans']),
               'pipeline_proposal_count': len(prepared['unpriced_pipeline_proposals']),
               'rejected_native_accesses': rejected,
               'automatic_rewrite_readiness': rewrite_readiness,
               'automatic_rewrite_report': rewrite_report_path,
               'implicit_rewriter_used_for_generation': False,
               'development_rewrite_validation_requested': verify_automatic_rewrites,
               'missing_baseline_costs': prepared['missing_baselines'],
               'output_contract': output_contract,
               'baseline_binding_evidence': binding_evidence,
               'generation_limits': prepared['limits'],
               'query_generation': {qid: {key: record.get(key) for key in
                   ('generation_complete', 'truncated', 'truncation_reasons', 'counts')}
                   for qid, record in prepared['queries'].items()},
               'manual_queries_or_catalog_used_for_generation': False,
               'uses_measured_query_latencies': False,
               'executes_database_queries': False,
               'input_sha256': {str(p): file_sha256(p)
                                for p in (enumeration_path, schema_path)}}
    if admission is not None:
        summary['budget_admission'] = {key: value for key, value in admission.items() if key != 'decisions'}
    if baseline_plans is not None:
        summary['input_sha256'][str(Path(baseline_plans).resolve())] = file_sha256(baseline_plans)
    write_json(output / 'generation-summary.json', summary)
    print(json.dumps({key: summary[key] for key in
                     ('status', 'candidate_count', 'job_count', 'pending_plan_count', 'pipeline_proposal_count')}),
          flush=True)
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--enumeration', type=Path, required=True)
    parser.add_argument('--schema', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--max-views', type=int)
    parser.add_argument('--max-plans', type=int, default=65536)
    parser.add_argument('--max-combinations', type=int, default=131072)
    parser.add_argument('--baseline-plans', type=Path,
                        help='Provenance manifest naming original-query metadata input/output and hashes')
    parser.add_argument('--budget-bytes', type=int,
                        help='Admit physical definitions within this estimated space before composing plans')
    parser.add_argument('--storage-estimates', type=Path,
                        help='Metadata storage-estimates.json; unknown sizes are deferred when B is supplied')
    parser.add_argument('--rewrite-probe', type=Path, default=DEFAULT_PROBE)
    parser.add_argument('--rewrite-timeout', type=float, default=60)
    parser.add_argument('--verify-automatic-rewrites', action='store_true',
                        help='Developer check only: also test implicit discovery of candidates; not needed to generate plans')
    args = parser.parse_args(argv)
    generate(args.enumeration, args.schema, args.output, max_views=args.max_views,
             max_plans=args.max_plans, max_combinations=args.max_combinations,
             baseline_plans=args.baseline_plans, budget_bytes=args.budget_bytes,
             storage_estimates=read_json(args.storage_estimates) if args.storage_estimates else None,
             rewrite_probe=args.rewrite_probe, rewrite_timeout=args.rewrite_timeout,
             verify_automatic_rewrites=args.verify_automatic_rewrites)


if __name__ == '__main__':
    main()
