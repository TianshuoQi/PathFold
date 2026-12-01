"""Re-enumerate an archived workload into a fresh, unpriced native view pool.

Only the enumerator and the metadata-only source-storage planner are run.
Original query text, frequencies, constraints, generation limits and bound
output columns are retained. Old query costs and observed candidate storage
never enter this pipeline. Implicit rewriting is a separate development check.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import copy
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

import yaml

from myscripts.enumerate_bi_history import (annotate_workload, read_json,
    validate_candidate_parameter_independence)
from myscripts.index_candidate_refinements import assign_candidate_ids
from myscripts.index_native_cost_catalog import hypothetical_native_catalog
from myscripts.index_runtime_batches import runner_environment
from myscripts.measure_index_runtime import EngineGuard
from selection.budget import estimate_candidates, budget_value, POLICY as STORAGE_POLICY
from selection.generate import restrict_scope, ARCHIVE
from selection.generate_rewrites import generate as generate_rewrites, read_baseline_binding
from selection.select import digest


REPOSITORY = Path(__file__).resolve().parents[1]
UPSTREAM_ADAPTER = ARCHIVE / 'NeuG/scripts/index/enumerate_hetionet_history.py'
RESERVE_POLICY = 'additional_catalog_file_block_reserve_per_candidate_v1'


def read(path):
    return read_json(path, share_references=True)


def save(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.tmp')
    with temporary.open('w') as output:
        json.dump(value, output, ensure_ascii=False, indent=2, sort_keys=True)
        output.write('\n')
    temporary.replace(path)


def sha(path):
    hasher = hashlib.sha256()
    with Path(path).open('rb') as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b''):
            hasher.update(chunk)
    return hasher.hexdigest()


def hashes(paths):
    return {str(Path(path).resolve()): sha(path) for path in paths}


def verify_hashes(expected):
    for path, expected_sha in expected.items():
        if sha(path) != expected_sha:
            raise ValueError('Frozen generation input changed: ' + path)


def source_job(source):
    path = source / 'prepare/job.json'
    return (copy.deepcopy(read(path)) if path.exists() else
            copy.deepcopy(read(source / 'enumeration/result.json')['input']))


def add_metadata_reserve(estimates, reserve_bytes):
    """Apply the common file-block reserve without candidate observations.

    The native model already includes 4 KiB per DDL. This additional reserve
    covers the catalog/metadata file allocation charged by deployment. Unknown
    source cardinalities remain unknown and cannot pass budget admission.
    """
    reserve_bytes = budget_value(reserve_bytes)
    result = copy.deepcopy(estimates)
    for candidate_id, estimate in result.items():
        if 'additional_metadata_reserve_bytes' in estimate:
            raise ValueError('Metadata reserve must be applied exactly once: ' + candidate_id)
        if estimate.get('status') != 'estimated':
            continue
        original = budget_value(estimate['estimated_bytes'])
        physical = estimate['physical_estimate']
        if budget_value(physical['estimated_bytes']) != original:
            raise ValueError('Physical and total storage estimates disagree: ' + candidate_id)
        estimate['estimated_bytes_before_additional_metadata_reserve'] = original
        estimate['estimated_bytes'] = original + reserve_bytes
        estimate['additional_metadata_reserve_bytes'] = reserve_bytes
        estimate['additional_metadata_reserve_policy'] = RESERVE_POLICY
        physical['estimated_bytes'] = original + reserve_bytes
        physical['additional_metadata_reserve_bytes'] = reserve_bytes
        physical['additional_metadata_reserve_policy'] = RESERVE_POLICY
    return result


def merge_source_degrees(base, schema, supplied):
    """Import only source-graph degree data from an enriched old catalog.

    Hypothetical edge/property statistics and their previous candidate IDs are
    excluded. The caller separately checks snapshot provenance and file hashes.
    """
    vertex_schema = {row['type_name']: row for row in schema['schema']['vertex_types']}
    edge_schema = {row['type_name']: row for row in schema['schema']['edge_types']}
    for name, known in [('vertex_type_statistics', vertex_schema), ('edge_type_statistics', edge_schema)]:
        original_rows = {row['type_name']: row for row in base[name]}
        supplied_rows = {row['type_name']: row for row in supplied[name]}
        if len(original_rows) != len(base[name]) or len(supplied_rows) != len(supplied[name]):
            raise ValueError('Duplicate source statistic type: ' + name)
        if set(original_rows) != set(known):
            raise ValueError('Original base schema/statistics type coverage differs: ' + name)
        for label, row in original_rows.items():
            if supplied_rows.get(label) != row or row['type_id'] != known[label]['type_id']:
                raise ValueError('Degree-statistics source base counts/types differ: ' + label)
    degrees = supplied.get('degree_statistics')
    if not degrees or degrees.get('complete') is not True:
        raise ValueError('Degree-statistics source must supply a complete source-graph section')
    if not supplied.get('degree_statistics_provenance'):
        raise ValueError('Degree-statistics source lacks provenance')
    vertices = {row['type_name']: row['count'] for row in base['vertex_type_statistics']}
    edge_counts = {(row['type_name'], pair['source_vertex'], pair['destination_vertex']): pair['count']
        for row in base['edge_type_statistics'] for pair in row['vertex_type_pair_statistics']}
    schema_pairs = {(label, pair['source_vertex'], pair['destination_vertex'])
        for label, row in edge_schema.items() for pair in row['vertex_type_pair_relations']}
    endpoints = {}

    def endpoint_key(endpoint):
        return tuple(endpoint[key] for key in ('relationship', 'source_vertex', 'destination_vertex', 'direction'))

    for endpoint in degrees.get('endpoints', []):
        key = endpoint_key(endpoint)
        if (key[:3] not in schema_pairs or key[:3] not in edge_counts or key[3] not in ('IN', 'OUT') or
                key[1] not in vertices or key[2] not in vertices):
            raise ValueError('Degree endpoint refers to a non-base schema type: ' + str(key))
        owner = key[1] if key[3] == 'OUT' else key[2]
        if endpoint['vertex_count'] != vertices[owner] or endpoint['edge_count'] != edge_counts[key[:3]]:
            raise ValueError('Degree endpoint counts disagree with source statistics: ' + str(key))
        if key in endpoints:
            raise ValueError('Duplicate degree endpoint: ' + str(key))
        endpoints[key] = owner
    expected = {(*key, direction) for key in edge_counts for direction in ('IN', 'OUT')}
    if set(endpoints) != expected:
        raise ValueError('Complete degree statistics omit a base endpoint')
    for pair in degrees.get('pairs', []):
        first, second = endpoint_key(pair['first']), endpoint_key(pair['second'])
        if first not in endpoints or second not in endpoints or endpoints[first] != endpoints[second]:
            raise ValueError('Degree pair refers to incompatible or non-base endpoints')
    result = copy.deepcopy(base)
    for name in ('degree_statistics', 'degree_statistics_provenance'):
        result[name] = copy.deepcopy(supplied[name])
    return result


def source_degree_override(source, path):
    source_experiment = read(source / 'experiment.json')
    degree_experiment_path = path.parent / 'experiment.json'
    degree_experiment = read(degree_experiment_path)
    if (not source_experiment.get('database_snapshot') or
            source_experiment.get('database_snapshot') != degree_experiment.get('database_snapshot') or
            source_experiment.get('database') != degree_experiment.get('database')):
        raise ValueError('Degree statistics must belong to the identical source database snapshot')
    result = merge_source_degrees(read(source / 'prepare/statistics.json'),
        yaml.safe_load((source / 'prepare/schema.yaml').read_text()), read(path))
    evidence = dict(source_statistics=str(path), source_statistics_sha256=sha(path),
        source_experiment=str(degree_experiment_path), source_experiment_sha256=sha(degree_experiment_path),
        database=source_experiment['database'], database_snapshot_sha256=digest(source_experiment['database_snapshot']),
        reused_fields=['degree_statistics', 'degree_statistics_provenance'],
        matching_base_vertex_types=len(result['vertex_type_statistics']),
        matching_base_edge_types=len(result['edge_type_statistics']),
        degree_endpoint_count=len(result['degree_statistics']['endpoints']),
        old_hypothetical_types_reused=False, query_costs_or_latencies_reused=False)
    return result, evidence


def candidate_inventory(enumeration):
    rows = []
    for candidate in enumeration['candidates']:
        # An exact source/layout fingerprint is deliberately stricter than
        # graph equivalence. Alias-renamed definitions may remain unmatched.
        source_layout = {key: candidate.get(key) for key in
            ('kind', 'storage', 'source_query', 'keys', 'nodes', 'columns', 'predicates', 'requires')}
        rows.append(dict(id=candidate['id'], definition_key=candidate['definition_key'],
            logical_definition_key=candidate.get('logical_definition_key'),
            exact_source_layout_sha256=digest(source_layout),
            source_query_sha256=digest(candidate['source_query'])))
    return rows


def pool_comparison(previous, current, previous_prepared, current_prepared):
    before, after = candidate_inventory(previous), candidate_inventory(current)
    old_keys, new_keys = ({row['definition_key']: row['id'] for row in rows} for rows in (before, after))
    signatures = []
    for rows in (before, after):
        buckets = defaultdict(list)
        for row in rows:
            buckets[row['exact_source_layout_sha256']].append(row['id'])
        signatures.append(buckets)
    exact_source_layout_mappings = [dict(exact_source_layout_sha256=key,
        previous_candidate_ids=signatures[0][key], current_candidate_ids=signatures[1][key])
        for key in sorted(signatures[0].keys() & signatures[1].keys())]

    def usage_counts(enumeration):
        counts = Counter((len(use.get('reads', [])), len(set(use.get('candidate_ids', []))))
                         for use in enumeration.get('uses', []))
        return [dict(read_count=reads, distinct_index_count=indices, count=count)
                for (reads, indices), count in sorted(counts.items())]

    def plans(prepared):
        return dict(plan_count=len(prepared['pending_plans']), job_count=len(prepared['jobs']),
            per_query_plan_count=dict(sorted(Counter(p['query_id'] for p in prepared['pending_plans']).items())),
            coverage={qid: {key: row.get(key) for key in
                ('generation_complete', 'truncated', 'truncation_reasons', 'unsupported', 'invalid_input_uses')}
                for qid, row in prepared['queries'].items()})

    return dict(status='differences_recorded_not_required_to_be_equal',
        candidate_identity_policy='exact definition and exact source/layout only; no inferred graph equivalence',
        previous_candidates=before, current_candidates=after,
        candidate_count=dict(previous=len(before), current=len(after)),
        retained_exact_definition_count=len(old_keys.keys() & new_keys.keys()),
        removed_definition_candidate_ids=sorted(old_keys[key] for key in old_keys.keys() - new_keys.keys()),
        added_definition_candidate_ids=sorted(new_keys[key] for key in new_keys.keys() - old_keys.keys()),
        exact_source_layout_mappings=exact_source_layout_mappings,
        exact_source_layout_merge_count=sum(len(row['previous_candidate_ids']) > 1 and
            len(row['current_candidate_ids']) == 1 for row in exact_source_layout_mappings),
        unclassified_identity_changes='Canonical alias/graph changes need the enumerator migration audit; no old storage reused',
        usage_count=dict(previous=len(previous.get('uses', [])), current=len(current.get('uses', []))),
        previous_usage_arities=usage_counts(previous), current_usage_arities=usage_counts(current),
        previous_plans=plans(previous_prepared), current_plans=plans(current_prepared),
        previous_query_search=previous.get('query_search'), current_query_search=current.get('query_search'),
        prior_query_costs_used=False, prior_candidate_observations_used=False)


def checkpoint(output, name, outputs, action):
    path = output / 'checkpoints' / (name + '.json')
    if path.exists():
        record = read(path)
        verify_hashes(record['artifact_sha256'])
        print(json.dumps(dict(event='stage_reused', stage=name)), flush=True)
        return
    print(json.dumps(dict(event='stage_started', stage=name)), flush=True)
    started = time.monotonic()
    action()
    record = dict(stage=name, seconds=time.monotonic() - started,
                  artifact_sha256=hashes(output / relative for relative in outputs))
    save(path, record)
    print(json.dumps(dict(event='stage_completed', stage=name, seconds=record['seconds'])), flush=True)


def regenerate(source, output, engine, *, budget_bytes=128000000,
               metadata_reserve_bytes=16384, timeout=1800, resume=False, degree_statistics=None):
    source, output, engine = (Path(path).resolve() for path in (source, output, engine))
    budget_bytes, metadata_reserve_bytes = map(budget_value, (budget_bytes, metadata_reserve_bytes))
    if not source.is_dir() or output.is_relative_to(source):
        raise ValueError('Use an output directory outside the existing source')
    if output.exists() != resume:
        raise ValueError('Use a fresh output directory, or --resume for the identical interrupted input')
    enumerator, probe = (engine / name for name in ('enumerate_bi_history', 'estimate_index_queries'))
    if not all(path.is_file() for path in (enumerator, probe)):
        raise ValueError('The frozen engine needs enumerate_bi_history and estimate_index_queries')
    # Both metadata children use exactly this library context and cannot invoke
    # FILL matching. No workload database path is included in either request.
    os.environ['LD_LIBRARY_PATH'] = str(engine) + (':' + os.environ['LD_LIBRARY_PATH']
                                                  if os.environ.get('LD_LIBRARY_PATH') else '')
    os.environ['NEUG_DISABLE_INDEX_REWRITE'] = '1'
    os.environ['NEUG_CARDINALITY_ESTIMATOR'] = 'selection'
    guards = {name: EngineGuard(path) for name, path in [('enumerator', enumerator), ('probe', probe)]}
    code_paths = [path for folder in ('myscripts', 'selection')
                  for path in (REPOSITORY / folder).glob('*.py')]
    code_paths.append(UPSTREAM_ADAPTER)
    code_before = hashes(code_paths)
    original_job = source_job(source)
    original_prepared = read(source / 'plans/prepared.json')
    limits = original_prepared['limits']
    if set(limits) != {'max_views', 'max_plans', 'max_combinations'}:
        raise ValueError('Archived generation limits need an explicit migration')
    expected_limits = dict(max_views=original_job['limits']['views'],
        max_plans=original_job['limits']['max_generated'],
        max_combinations=original_job['limits']['max_combinations'])
    if limits != expected_limits:
        raise ValueError('Original enumerator and complete-plan limits disagree')
    contracts, binding_evidence = read_baseline_binding(source / 'prepare/baseline-binding.json',
        {'input': original_job}, source / 'prepare/schema.yaml')
    if set(contracts or {}) != {'baseline:' + query['id'] for query in original_job['queries']}:
        raise ValueError('Every original query must have a provenance-bound output contract')
    if any(contracts[qid]['columns'] != original_prepared['baseline_plans'][qid]['columns'] for qid in contracts):
        raise ValueError('Original prepared output contract differs from bound provenance')
    inputs = [source / name for name in ('experiment.json', 'enumeration/result.json',
        'plans/prepared.json', 'prepare/schema.yaml', 'prepare/statistics.json', 'prepare/baseline-binding.json')]
    inputs += [Path(path) for path in binding_evidence['input_sha256']]
    if (source / 'prepare/job.json').exists():
        inputs.append(source / 'prepare/job.json')
    inputs += [path for path in (source / 'prepare').iterdir() if path.is_file()]
    if (source / 'workload.json').exists():
        inputs.append(source / 'workload.json')
    degree_evidence = None
    if degree_statistics is not None:
        degree_statistics = Path(degree_statistics).resolve()
        enriched_statistics, degree_evidence = source_degree_override(source, degree_statistics)
        inputs += [degree_statistics, degree_statistics.parent / 'experiment.json']
    manifest = dict(source=str(source), output=str(output), engine=str(engine),
        engine_digests={name: guard.digest for name, guard in guards.items()},
        input_sha256=hashes(inputs), implementation_snapshot_sha256=code_before,
        budget_bytes=budget_bytes, metadata_reserve_bytes=metadata_reserve_bytes,
        degree_statistics=str(degree_statistics) if degree_statistics else None,
        limits=limits, timeout=timeout, source_job_sha256=digest(original_job),
        builder_environment={name: value for name, value in sorted(os.environ.items())
            if name == 'LD_LIBRARY_PATH' or name.startswith(('NEUG_DISABLE_', 'NEUG_ENABLE_'))},
        source_query_costs_used=False, source_observed_candidate_storage_used=False,
        implicit_rewrite_validation_requested=False)
    manifest_path = output / 'input-manifest.json'
    if resume:
        if read(manifest_path) != manifest:
            raise ValueError('Resume inputs, implementation or frozen engine changed')
    else:
        output.mkdir(parents=True)
        save(manifest_path, manifest)

    def prepare():
        folder = output / 'prepare'
        folder.mkdir()
        for path in (source / 'prepare').iterdir():
            if path.is_file() and path.name != 'job.json':
                shutil.copyfile(path, folder / path.name)
        job = copy.deepcopy(original_job)
        job['schema'] = str(folder / 'schema.yaml')
        save(folder / 'job.json', job)
        if degree_evidence is not None:
            save(folder / 'statistics.json', enriched_statistics)
            save(folder / 'degree-statistics-reuse.json', degree_evidence)
        if (source / 'workload.json').exists():
            shutil.copyfile(source / 'workload.json', output / 'workload.json')
        cfg = read(source / 'experiment.json')
        cfg.update(source_experiment=str(source / 'experiment.json'),
            enumerator=str(enumerator), probe=str(probe),
            probe_digest=guards['probe'].digest, enumeration_digest=guards['enumerator'].digest,
            catalog_policy='hypothetical_metadata_only; no database execution during generation',
            candidate_budget_bytes=budget_bytes, candidate_budget_policy=STORAGE_POLICY,
            additional_metadata_reserve_bytes=metadata_reserve_bytes,
            input_hashes={str(path): sha(path) for path in folder.iterdir() if path.is_file()})
        # Runtime/rewriter binaries belong to the subsequent independent
        # validation experiment, so the fresh generation digest is separate.
        cfg['generation_engine_digests'] = manifest['engine_digests']
        save(output / 'experiment.json', cfg)
        (output / 'engine').symlink_to(engine, target_is_directory=True)

    prepare_outputs = ['prepare/job.json', 'prepare/schema.yaml', 'prepare/statistics.json',
                       'prepare/baseline-binding.json', 'experiment.json']
    if degree_evidence is not None:
        prepare_outputs.append('prepare/degree-statistics-reuse.json')
    checkpoint(output, 'prepare', prepare_outputs, prepare)

    def enumerate_fresh():
        folder = output / 'enumeration'
        folder.mkdir(exist_ok=True)
        with (folder / 'engine.log').open('w') as log:
            subprocess.run([str(enumerator), str(output / 'prepare/job.json'), str(folder / 'raw-result.json')],
                stdout=log, stderr=subprocess.STDOUT, check=True, timeout=timeout, env=runner_environment())
        result = read(folder / 'raw-result.json')
        result['input'] = read(output / 'prepare/job.json')
        assign_candidate_ids(result)
        annotate_workload(result)
        if original_job.get('scope') == 'proper_subpaths':
            result = restrict_scope(result)
        elif original_job.get('scope') not in (None, 'all'):
            raise ValueError('Unsupported archived scope: ' + str(original_job['scope']))
        validate_candidate_parameter_independence(result)
        candidate_ids = {candidate['definition_key']: candidate['id'] for candidate in result['candidates']}
        for row in result.get('candidate_workload', []):
            row['candidate_id'] = candidate_ids[row['definition_key']]
        save(folder / 'result.json', result)

    checkpoint(output, 'enumeration', ['enumeration/result.json', 'enumeration/raw-result.json'], enumerate_fresh)

    def storage():
        estimates = estimate_candidates(read(output / 'enumeration/result.json'), output / 'prepare/schema.yaml',
            output / 'prepare/statistics.json', probe, output / 'enumeration/budget', timeout=timeout)
        save(output / 'enumeration/budget/base-storage-estimates.json', estimates)
        adjusted = add_metadata_reserve(estimates, metadata_reserve_bytes)
        save(output / 'enumeration/budget/storage-estimates.json', adjusted)
        save(output / 'enumeration/budget/storage-policy.json', dict(policy=STORAGE_POLICY,
            additional_reserve_policy=RESERVE_POLICY, additional_reserve_bytes=metadata_reserve_bytes,
            prior_candidate_observations_used=False, storage_is_proven_bound=False,
            statuses=dict(Counter(value['status'] for value in adjusted.values()))))

    checkpoint(output, 'storage', ['enumeration/budget/base-storage-estimates.json',
        'enumeration/budget/storage-estimates.json', 'enumeration/budget/storage-policy.json'], storage)

    def generate():
        if (output / 'plans').exists():
            raise ValueError('Incomplete plans directory is preserved; choose a new output for a failed generation stage')
        generate_rewrites(output / 'enumeration/result.json', output / 'prepare/schema.yaml', output / 'plans',
            **limits, baseline_plans=output / 'prepare/baseline-binding.json', budget_bytes=budget_bytes,
            storage_estimates=read(output / 'enumeration/budget/storage-estimates.json'),
            verify_automatic_rewrites=False)
        prepared = read(output / 'plans/prepared.json')
        if prepared['output_contract']['status'] != 'available':
            raise ValueError('Fresh pool lost original bound output contracts')

    checkpoint(output, 'generation', ['plans/prepared.json', 'plans/native-enumeration.json',
        'plans/native-accesses.json', 'plans/native-builds.json', 'plans/admitted-enumeration.json',
        'plans/budget-admission.json', 'plans/generation-summary.json'], generate)

    def catalog():
        folder = output / 'catalog'
        folder.mkdir(exist_ok=True)
        estimates = read(output / 'enumeration/budget/storage-estimates.json')
        result = hypothetical_native_catalog(read(output / 'plans/admitted-enumeration.json'),
            yaml.safe_load((output / 'prepare/schema.yaml').read_text()),
            read(output / 'prepare/statistics.json'), estimates)
        if result['failures']:
            save(folder / 'failures.json', result['failures'])
            raise ValueError('Fresh hypothetical catalog is incomplete; see catalog/failures.json')
        if digest(result['builds']) != digest(read(output / 'plans/native-builds.json')):
            raise ValueError('Hypothetical catalog and generated FILL definitions disagree')
        if result['enumeration']['candidates'] != read(output / 'plans/native-enumeration.json')['candidates']:
            raise ValueError('Hypothetical catalog and generated candidates disagree')
        (folder / 'schema.yaml').write_text(yaml.safe_dump(result['schema'], sort_keys=False))
        save(folder / 'statistics.json', result['statistics'])
        save(folder / 'evidence.json', result['evidence'])
        space = {candidate['id']: dict(value=estimates[candidate['enumerated_candidate_id']]['estimated_bytes'],
            unit='bytes', evidence='estimated', provenance=STORAGE_POLICY + '+' + RESERVE_POLICY,
            is_proven_bound=False) for candidate in result['enumeration']['candidates']}
        save(folder / 'completed.json', dict(storage=space, catalog_kind='hypothetical', physical_builds=0,
            builds_sha256=sha(output / 'plans/native-builds.json'), engine_digest=guards['probe'].digest,
            input_sha256=hashes([folder / 'schema.yaml', folder / 'statistics.json',
                output / 'plans/budget-admission.json', output / 'enumeration/budget/storage-estimates.json'])))

    checkpoint(output, 'catalog', ['catalog/schema.yaml', 'catalog/statistics.json',
        'catalog/evidence.json', 'catalog/completed.json'], catalog)
    current = read(output / 'enumeration/result.json')
    prepared = read(output / 'plans/prepared.json')
    comparison = pool_comparison(read(source / 'enumeration/result.json'), current, original_prepared, prepared)
    save(output / 'comparison.json', comparison)
    loaded = {str(Path(module.__file__).resolve()) for module in list(sys.modules.values())
        if getattr(module, '__file__', None) and str(Path(module.__file__).resolve()) in code_before}
    loaded.add(str(Path(__file__).resolve()))
    if original_job.get('scope') == 'proper_subpaths':
        loaded.add(str(UPSTREAM_ADAPTER.resolve()))  # Dynamic adapter is not registered in sys.modules.
    implementation = {path: code_before[path] for path in sorted(loaded)}
    verify_hashes(implementation)
    verify_hashes(manifest['input_sha256'])
    for guard in guards.values():
        guard.verify(full=True)
    archives = {}
    for path in implementation:
        relative = Path(path).relative_to(REPOSITORY)
        destination = output / 'generator-source' / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, destination)
        archives[str(relative)] = sha(destination)
    native = read(output / 'plans/native-enumeration.json')
    generation_summary = read(output / 'plans/generation-summary.json')
    summary = dict(status='generated_pending_independent_pricing', source=str(source), output=str(output),
        query_count=len(original_job['queries']),
        requests=sum(execution['count'] for query in original_job['queries'] for execution in query['executions']),
        scoped_enumerated_candidate_count=len(current['candidates']), scoped_usage_count=len(current['uses']),
        native_candidate_count=len(native['candidates']), native_usage_count=len(native['uses']),
        pending_plan_count=len(prepared['pending_plans']), job_count=len(prepared['jobs']),
        pipeline_proposal_count=len(prepared['unpriced_pipeline_proposals']),
        original_queries_frequencies_constraints_and_limits_preserved=True,
        candidate_ids_and_counts_required_to_match_previous=False,
        source_databases_opened=0, physical_index_builds=0, implicit_rewrite_searches=0,
        source_storage_metadata_planning=True, full_query_execution_costs_supplied=False,
        measured_query_latencies_used=False, prior_candidate_observations_used=False,
        baseline_metadata_reused='original typed output contract only; no old costs',
        rejected_native_accesses=generation_summary['rejected_native_accesses'],
        generation_limits=limits, metadata_reserve_bytes=metadata_reserve_bytes,
        degree_statistics_reuse=degree_evidence,
        engine_digests=manifest['engine_digests'], implementation_sha256=implementation,
        archived_implementation_sha256=archives,
        python_runtime=dict(version=sys.version, executable=sys.executable, yaml_version=yaml.__version__),
        checkpoints={path.stem: read(path) for path in sorted((output / 'checkpoints').glob('*.json'))},
        comparison_sha256=sha(output / 'comparison.json'),
        input_manifest_sha256=sha(output / 'input-manifest.json'))
    save(output / 'regeneration.json', summary)
    print(json.dumps({key: value for key, value in summary.items() if key not in
        ('implementation_sha256', 'archived_implementation_sha256', 'checkpoints', 'python_runtime',
         'rejected_native_accesses')}), flush=True)
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--engine', type=Path, required=True, help='Frozen directory containing both metadata binaries')
    parser.add_argument('--budget-bytes', type=int, default=128000000)
    parser.add_argument('--metadata-reserve-bytes', type=int, default=16384)
    parser.add_argument('--degree-statistics', type=Path,
                        help='Same-snapshot source degree data; adjacent experiment.json supplies snapshot provenance')
    parser.add_argument('--timeout', type=float, default=1800)
    parser.add_argument('--resume', action='store_true')
    args = parser.parse_args(argv)
    allowed = {str((args.engine / name).resolve()) for name in
               ('enumerate_bi_history', 'estimate_index_queries')}
    allowed.add('ldd')
    process_calls = []

    def metadata_processes_only(event, arguments):
        if event == 'subprocess.Popen':
            executable = os.fsdecode(arguments[0])
            if executable not in allowed:
                raise RuntimeError('Fresh generation cannot run another executable: ' + executable)
            process_calls.append(dict(executable=executable, arguments=arguments[1]))
        elif event in {'os.system', 'os.posix_spawn', 'pty.spawn', 'socket.connect'}:
            raise RuntimeError('Fresh generation cannot execute this operation: ' + event)

    sys.addaudithook(metadata_processes_only)
    regenerate(args.source, args.output, args.engine, budget_bytes=args.budget_bytes,
        metadata_reserve_bytes=args.metadata_reserve_bytes, timeout=args.timeout, resume=args.resume,
        degree_statistics=args.degree_statistics)
    audit_path = args.output / 'external-process-audit.json'
    previous = read(audit_path) if audit_path.exists() else {'calls': [], 'invocations': []}
    previous['calls'].extend(process_calls)
    previous.setdefault('invocations', []).append(dict(resumed=args.resume, process_count=len(process_calls)))
    previous.update(database_runner_calls=0, implicit_rewriter_probe_calls=0)
    save(audit_path, previous)


if __name__ == '__main__':
    main()
