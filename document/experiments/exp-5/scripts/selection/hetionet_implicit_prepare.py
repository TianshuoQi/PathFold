"""Prepare a fresh, common Hetionet candidate pool for implicit-index trials.

Only the owned baseline clone is opened. Candidates are registered in metadata
and priced against a hypothetical catalog; this module never builds their FILLs.
Completed stages are immutable and reusable only with the same inputs and tools.
Calling ``prepare`` performs the preparation; importing this module does no work.
"""
import copy
import hashlib
import json
from pathlib import Path
import subprocess

import yaml

from myscripts.enumerate_bi_history import (
    annotate_workload, read_json, validate_candidate_parameter_independence,
)
from myscripts.estimate_bi_index_costs import (
    MODEL, UNIT, Statistics, estimate_plan, validate_probe_preparation,
)
from myscripts.estimate_joint_index_plans import prepare_joint_jobs
from myscripts.index_candidate_refinements import assign_candidate_ids
from myscripts.index_native_cost_catalog import hypothetical_native_catalog
from myscripts.index_runtime_batches import dump, fingerprint, runner_environment
from myscripts.index_cost_preparation import cost_job, provenance as cost_preparation, validate as validate_cost_preparation
from myscripts.index_statistics_cost_model import COST_MODEL_VERSION
from myscripts.measure_index_runtime import (
    EngineGuard, clone_owned_database, normalize_owned_clone, snapshot,
)
from .budget import POLICY as STORAGE_POLICY, budget_value, estimate_candidates
from .check_automatic_rewrites import check, require_automatic_witnesses
from .estimate import priced_problem
from .generate import prepare_job, restrict_scope
from .generate_rewrites import read_baseline_binding


VERSION = 'hetionet-implicit-common-pool-prepare-v3-production-costs'
LIMITS = {'path': 3, 'views': 4, 'max_generated': 1000000,
          'max_combinations': 1000000, 'complete': False, 'prefixes': False}
REPO = Path(__file__).resolve().parents[1]


def _sha(path):
    result = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            result.update(chunk)
    return result.hexdigest()


def _read(path):
    return read_json(Path(path), share_references=True)


def _save(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    dump(path, value)


class _Stages:
    def __init__(self, root, context):
        self.root = root
        self.context = fingerprint(context)
        self.folder = root / 'prepare/checkpoints'
        self.folder.mkdir(parents=True, exist_ok=True)

    def run(self, name, inputs, outputs, action):
        """Check content identity, not merely the presence of old output files."""
        checkpoint = self.folder / (name + '.json')
        key = fingerprint({'context': self.context, 'inputs': inputs})
        paths = [self.root / path for path in outputs]
        if checkpoint.exists():
            saved = _read(checkpoint)
            if saved.get('key') != key or set(saved.get('outputs', {})) != set(outputs):
                raise ValueError('Preparation stage inputs changed: ' + name)
            for relative, expected in saved['outputs'].items():
                path = self.root / relative
                if not path.is_file() or _sha(path) != expected:
                    raise ValueError('Completed preparation artifact changed: ' + str(path))
            print(json.dumps({'preparation_stage': name, 'status': 'reused'}), flush=True)
            return
        print(json.dumps({'preparation_stage': name, 'status': 'running'}), flush=True)
        action()
        _save(checkpoint, {'key': key, 'outputs': {
            relative: _sha(path) for relative, path in zip(outputs, paths)}})
        print(json.dumps({'preparation_stage': name, 'status': 'complete'}), flush=True)


def _metadata(probe, request, folder, stem, guard, timeout=1800, *, for_cost=False):
    """Run the current planner and require an exact, successful metadata batch."""
    folder.mkdir(parents=True, exist_ok=True)
    request = copy.deepcopy(request)
    if for_cost:
        stats = _read(request['stats_path']) if request.get('stats_path') else {}
        request['queries'] = [cost_job(job, job.get('cost_owner', job['id'].removeprefix('baseline:')),
                                      stats) for job in request.get('queries', [])]
    elif request.get('stats_path'):
        stats = _read(request['stats_path'])
        if stats.get('selection_statistics', {}).get('cost_model_version') == 'physical-work-v1':
            for job in request.get('queries', []):
                job.update(execution_plan=True, physical_features=True)
    ip, op = folder / (stem + '-input.json'), folder / (stem + '-output.json')
    _save(ip, request)
    # An incomplete old attempt is never interpreted as the new process's output.
    op.unlink(missing_ok=True)
    guard.verify()
    with (folder / (stem + '.log')).open('w') as log:
        subprocess.run([str(probe), str(ip), str(op)], check=True, timeout=timeout,
                       stdout=log, stderr=subprocess.STDOUT, env=runner_environment())
    result = validate_probe_preparation(request, _read(op))
    if for_cost:
        validate_cost_preparation(request['queries'], result)
    expected = [job['id'] for job in request.get('queries', [])]
    actual = [row['id'] for row in result.get('queries', [])]
    if (result.get('complete') is not True or result.get('executes_queries') is not False
            or len(set(expected)) != len(expected) or actual != expected
            or any(row.get('ok') is not True for row in result.get('queries', []))):
        raise ValueError('Incomplete or unsuccessful metadata batch: ' + str(op))
    guard.verify()
    return result


def prepare(root, database, history, runner, probe, enumerator, rewrite_probe, budgets, *,
            cost_model_version=None):
    """Freeze, generate, audit and price one pool shared by every supplied budget.

    Repeating this call resumes completed stages without rebuilding them. Input,
    binary, implementation or artifact changes require a fresh experiment root.
    No experiment.json is written; the caller owns measurement orchestration.
    """
    root, database, history, runner, probe, enumerator, rewrite_probe = (
        Path(path).resolve() for path in
        (root, database, history, runner, probe, enumerator, rewrite_probe))
    budgets = [budget_value(value) for value in budgets]
    if cost_model_version not in (None, 'execution-work-v1', 'execution-work-v2'):
        raise ValueError('Unsupported complete-request cost model override: ' + str(cost_model_version))
    if not budgets or len(set(budgets)) != len(budgets):
        raise ValueError('Expected distinct nonnegative experiment budgets')
    if root == database or database in root.parents or root in database.parents:
        raise ValueError('Experiment and source database paths must be disjoint')
    if not database.is_dir() or not history.is_file():
        raise ValueError('Expected an existing database directory and history file')
    job = prepare_job(history)
    guards = {name: EngineGuard(path) for name, path in (
        ('engine', runner), ('probe', probe), ('enumerator', enumerator),
        ('rewrite_probe', rewrite_probe))}
    original_snapshot = snapshot(database)
    if not original_snapshot:
        raise ValueError('Source database is empty')
    implementation_paths = [Path(__file__).resolve()] + [REPO / relative for relative in (
        'selection/generate.py', 'selection/generate_rewrites.py', 'selection/budget.py',
        'selection/estimate.py', 'selection/coverage.py', 'selection/check_automatic_rewrites.py',
        'selection/production_catalog_cost.py', 'selection/count_graph_semantics.py',
        'selection/verify_bound_count_semantics.py',
        'myscripts/enumerate_bi_history.py', 'myscripts/index_candidate_refinements.py',
        'myscripts/index_native_materialization.py', 'myscripts/index_native_cost_catalog.py',
        'myscripts/index_native_storage_model.py', 'myscripts/estimate_bi_index_costs.py',
        'myscripts/index_physical_cost_model.py',
        'myscripts/index_cost_preparation.py', 'myscripts/index_execution_costs.py',
        'myscripts/index_execution_work_model.py',
        'myscripts/estimate_native_index_costs.py', 'myscripts/index_statistics_cost_model.py',
        'myscripts/estimate_joint_index_plans.py', 'myscripts/rewrite_index_query.py',
        'myscripts/measure_index_runtime.py', 'myscripts/index_runtime_batches.py')]
    context = {'version': VERSION, 'database': str(database), 'history': str(history),
        'history_sha256': _sha(history), 'source_snapshot': original_snapshot,
        'upstream_prepared_job_sha256': fingerprint(job), 'budgets': budgets, 'limits': LIMITS,
        'cost_model_override': cost_model_version,
        'tools': {name: {'path': str(path), 'digest': guards[name].digest}
                  for name, path in (('engine', runner), ('probe', probe),
                                     ('enumerator', enumerator), ('rewrite_probe', rewrite_probe))},
        'implementation_sha256': {str(path.relative_to(REPO)): _sha(path)
                                  for path in implementation_paths},
        'candidate_pool_policy': 'same_full_pool_for_all_budgets_no_admission',
        'storage_policy': STORAGE_POLICY, 'normalization_commands': ['RETURN 1']}
    # JSON roundtrip makes snapshot tuples comparable to a persisted manifest.
    context = json.loads(json.dumps(context))
    session = root / 'prepare/session.json'
    if session.exists():
        if _read(session) != context:
            raise ValueError('Preparation inputs changed; use a fresh experiment root')
    else:
        # A caller may already have written its own experiment manifest or log.
        for relative in ('prepare', 'enumeration', 'plans', 'catalog', 'estimated'):
            path = root / relative
            if path.exists() and (not path.is_dir() or any(path.iterdir())):
                raise ValueError('Unowned preparation artifacts already exist: ' + str(path))
        _save(session, context)
    stages = _Stages(root, context)
    base = root / 'prepare/base-db'
    schema, statistics = root / 'prepare/schema.yaml', root / 'prepare/statistics.json'

    def verify_source():
        if snapshot(database) != original_snapshot:
            raise ValueError('Source database changed during preparation')
        for guard in guards.values():
            guard.verify()

    def clone():
        marker = base / '.index-runtime-sandbox'
        ownership = {'source': str(database), 'context': fingerprint(context)}
        if not base.exists():
            clone_owned_database(database, base, fingerprint(context))
        elif not marker.is_file() or _read(marker) != ownership:
            raise ValueError('Refusing to open an unowned baseline clone')
        normalize_owned_clone(runner, base, root / 'prepare', guard=guards['engine'], timeout=1800)
        verify_source()
        _save(root / 'prepare/base-db-snapshot.json', snapshot(base))

    stages.run('clone', {}, ['prepare/base-db-snapshot.json',
        'prepare/baseline-normalization.json'], clone)
    if snapshot(base) != [tuple(row) for row in _read(root / 'prepare/base-db-snapshot.json')]:
        raise ValueError('Owned baseline clone changed after normalization')

    def export():
        _metadata(probe, {'database_path': str(base), 'queries': [],
                         'schema_output': str(schema), 'stats_output': str(statistics)},
                  root / 'prepare', 'export', guards['probe'])
        verify_source()

    stages.run('export', {}, ['prepare/schema.yaml', 'prepare/statistics.json',
        'prepare/export-input.json', 'prepare/export-output.json'], export)
    job['schema'] = str(schema)
    job['schema_sha256'] = _sha(schema)
    job['history_metadata']['upstream_schema_sha256'] = job['history_metadata'].get('schema_sha256')
    job['history_metadata']['schema_sha256'] = _sha(schema)
    job['history_metadata']['schema_source'] = 'current_probe_export_of_owned_baseline_clone'
    job['limits'].update(LIMITS)
    job_path = root / 'enumeration/prepared-history.json'

    def enumerate_pool():
        _save(job_path, job)
        raw_path = root / 'enumeration/raw-result.json'
        with (root / 'enumeration/enumeration.log').open('w') as log:
            subprocess.run([str(enumerator), str(job_path), str(raw_path)], check=True,
                           timeout=1800, stdout=log, stderr=subprocess.STDOUT,
                           env=runner_environment())
        raw = _read(raw_path)
        raw['input'] = copy.deepcopy(job)
        assign_candidate_ids(raw)
        annotate_workload(raw)
        identifiers = {candidate['definition_key']: candidate['id'] for candidate in raw['candidates']}
        for row in raw['candidate_workload']:
            row['candidate_id'] = identifiers[row['definition_key']]
        validate_candidate_parameter_independence(raw)
        _save(root / 'enumeration/raw-enumeration.json', raw)

    stages.run('enumerate', {'job': job}, ['enumeration/prepared-history.json',
        'enumeration/raw-result.json', 'enumeration/raw-enumeration.json'], enumerate_pool)

    def audit_raw():
        audit_folder = root / 'enumeration/automatic-rewrites'
        attempt = 1
        while audit_folder.exists():
            attempt += 1
            audit_folder = root / ('enumeration/automatic-rewrites-attempt-' + str(attempt))
        report = check(root / 'enumeration/raw-enumeration.json', schema,
                       audit_folder, probe=rewrite_probe, timeout=60)
        # Preserve failures as evidence, but only checkpoint an entirely ready pool.
        _save(root / 'enumeration/automatic-rewrite-report.json', report)
        readiness = require_automatic_witnesses(report)
        _save(root / 'enumeration/automatic-rewrite-readiness.json', readiness)

    stages.run('raw-production-audit', {'raw_sha256': _sha(root / 'enumeration/raw-enumeration.json')},
        ['enumeration/automatic-rewrite-report.json', 'enumeration/automatic-rewrite-readiness.json'], audit_raw)

    def scope_pool():
        final = restrict_scope(_read(root / 'enumeration/raw-enumeration.json'))
        validate_candidate_parameter_independence(final)
        _save(root / 'enumeration/result.json', final)

    stages.run('scope', {}, ['enumeration/result.json'], scope_pool)
    enumeration_path = root / 'enumeration/result.json'
    enumeration = _read(enumeration_path)

    def source_estimates():
        estimates = estimate_candidates(enumeration, schema, statistics, probe,
                                        root / 'enumeration/budget', timeout=1800)
        expected = {candidate['id'] for candidate in enumeration['candidates']}
        if set(estimates) != expected or any(
                estimate.get('status') != 'estimated' or estimate.get('estimated_bytes') is None
                for estimate in estimates.values()):
            raise ValueError('Every candidate requires a metadata storage estimate; no pool pruning is allowed')

    stages.run('storage', {}, ['enumeration/budget/storage-estimates.json'], source_estimates)

    def catalog():
        estimates = _read(root / 'enumeration/budget/storage-estimates.json')
        virtual = hypothetical_native_catalog(enumeration, yaml.safe_load(schema.read_text()),
                                               _read(statistics), estimates)
        _save(root / 'catalog/failures.json', virtual['failures'])
        if virtual['failures']:
            raise ValueError('Incomplete hypothetical native catalog; see catalog/failures.json')
        native = virtual['enumeration']
        if (len(native['candidates']) != len(enumeration['candidates'])
                or {c['id'] for c in native['candidates']} != set(virtual['builds'])
                or set(virtual['accesses']) != set(virtual['builds'])):
            raise ValueError('Native conversion must preserve the complete candidate pool')
        for name, value in (('native-enumeration', native), ('native-builds', virtual['builds']),
                            ('native-accesses', virtual['accesses'])):
            _save(root / ('plans/' + name + '.json'), value)
        (root / 'catalog/schema.yaml').write_text(yaml.safe_dump(virtual['schema'], sort_keys=False))
        _save(root / 'catalog/statistics.json', virtual['statistics'])
        _save(root / 'catalog/evidence.json', virtual['evidence'])
        storage = {c['id']: {'value': estimates[c['enumerated_candidate_id']]['estimated_bytes'],
            'unit': 'bytes', 'evidence': 'estimated', 'provenance': STORAGE_POLICY,
            'is_proven_bound': False} for c in native['candidates']}
        _save(root / 'catalog/completed.json', {'storage': storage, 'catalog_kind': 'hypothetical',
            'physical_builds': 0, 'engine_digest': guards['engine'].digest,
            'builds_sha256': _sha(root / 'plans/native-builds.json'),
            'input_sha256': {str(root / relative): _sha(root / relative) for relative in (
                'catalog/schema.yaml', 'catalog/statistics.json',
                'enumeration/result.json', 'enumeration/budget/storage-estimates.json')}})

    stages.run('catalog', {}, ['plans/native-enumeration.json', 'plans/native-builds.json',
        'plans/native-accesses.json', 'catalog/schema.yaml', 'catalog/statistics.json',
        'catalog/evidence.json', 'catalog/completed.json'], catalog)
    native = _read(root / 'plans/native-enumeration.json')
    baselines = [{'id': 'baseline:' + query['id'], 'cypher': query['cypher'],
        'parameter_types': query.get('parameter_types', {}), 'wire_columns': True}
        for query in native['input']['queries']]

    def bind_baselines():
        _metadata(probe, {'schema': str(schema), 'stats_path': str(statistics), 'queries': baselines},
                  root / 'prepare', 'baseline', guards['probe'])
        _save(root / 'prepare/baseline-binding.json', {
            'metadata_input': str(root / 'prepare/baseline-input.json'),
            'metadata_output': str(root / 'prepare/baseline-output.json'),
            'input_sha256': {str(path): _sha(path) for path in (
                root / 'prepare/baseline-input.json', root / 'prepare/baseline-output.json', schema)}})

    stages.run('baseline-contract', {}, ['prepare/baseline-input.json', 'prepare/baseline-output.json',
        'prepare/baseline-binding.json'], bind_baselines)
    contracts, binding_evidence = read_baseline_binding(root / 'prepare/baseline-binding.json', native, schema)
    if set(contracts) != {row['id'] for row in baselines}:
        raise ValueError('Every original query must expose its typed public output contract')

    def compose():
        prepared = prepare_joint_jobs(native, {c['id']: c for c in native['candidates']},
            _read(root / 'plans/native-accesses.json'), max_views=LIMITS['views'],
            max_plans=LIMITS['max_generated'], max_combinations=LIMITS['max_combinations'],
            baseline_plans=contracts)
        prepared['baseline_plans'] = contracts
        prepared['baseline_binding_evidence'] = binding_evidence
        prepared['output_contract'] = {'status': 'available', 'column_namespace': 'wire',
            'public_names': 'restored_from_original_query_wire_contract',
            'rewritten_output_types': 'pending_metadata_planning'}
        _save(root / 'plans/prepared-unpriced.json', prepared)

    stages.run('compose', {}, ['plans/prepared-unpriced.json'], compose)

    def price():
        prepared = _read(root / 'plans/prepared-unpriced.json')
        jobs = baselines + [{**job, 'wire_columns': True,
                            'cost_owner': prepared['job_records'][job['id']]['owner']}
                           for job in prepared['jobs']]
        cost_statistics = _read(root / 'catalog/statistics.json')
        if cost_model_version:
            cost_statistics.setdefault('selection_statistics', {})['cost_model_version'] = cost_model_version
        _save(root / 'estimated/cost-statistics.json', cost_statistics)
        production_costs = cost_statistics.get('selection_statistics', {}).get('cost_model_version') in ('execution-work-v1', 'execution-work-v2')
        if production_costs:
            from .production_catalog_cost import price as price_production_catalogs
            raw = price_production_catalogs(native, prepared, _read(root / 'plans/native-builds.json'),
                yaml.safe_load(schema.read_text()), root / 'catalog/schema.yaml',
                root / 'estimated/cost-statistics.json', rewrite_probe, root / 'estimated',
                guards['rewrite_probe'])
        else:
            raw = _metadata(probe, {'schema': str(root / 'catalog/schema.yaml'),
                'stats_path': str(root / 'estimated/cost-statistics.json'), 'queries': jobs,
                'checkpoint_every': 64}, root / 'estimated', 'metadata', guards['probe'], timeout=3600,
                for_cost=True)
        records = {row['id']: row for row in raw['queries']}
        for row in raw['queries']:
            owner = (row['id'] if row['id'].startswith('baseline:') else
                     'baseline:' + prepared['job_records'][row['id']]['owner'])
            if (row.get('wire_column_source') != 'GResultSchema_alias_contract'
                    or row.get('wire_columns') != contracts[owner]['columns']):
                raise ValueError('Rewritten public result contract differs: ' + row['id'])
        stats = Statistics(raw['statistics'])
        costs = {job['id']: estimate_plan(records[job['id']], job['cypher'], stats) for job in jobs}
        prepared['missing_baselines'] = []
        prepared['output_contract']['rewritten_output_types'] = 'validated_by_current_metadata_planner'
        state = _read(root / 'catalog/completed.json')
        provenance = {'preparation_version': VERSION, 'parameter_cost_policy':
            'complete request after execution preparation; no runtime latency oracle',
            'cost_preparation': cost_preparation(),
            'production_cost_provenance': raw.get('production_cost_provenance'),
            'statistics_sha256': fingerprint(raw['statistics']),
            'native_builds_sha256': state['builds_sha256'], 'engine_digest': guards['engine'].digest,
            'planner_engine_digest': guards['rewrite_probe' if production_costs else 'probe'].digest,
            'catalog_kind': 'hypothetical',
            'storage_evidence': 'metadata_estimate', 'runtime_measurements_used_for_selection': False,
            'pool_policy': context['candidate_pool_policy'], 'budgets': budgets,
            'implementation_sha256': context['implementation_sha256'],
            'raw_automatic_rewrite_report_sha256': _sha(root / 'enumeration/automatic-rewrite-report.json'),
            'metadata_input_sha256': _sha(root / 'estimated/metadata-input.json'),
            'metadata_output_sha256': _sha(root / 'estimated/metadata-output.json'),
            'source_schema_sha256': _sha(schema), 'source_statistics_sha256': _sha(statistics)}
        problem = priced_problem(native, prepared, state['storage'], costs, provenance=provenance)
        model_stats = raw['statistics'].get('selection_statistics', {})
        model_version = (model_stats['cost_model_version'] if model_stats.get('cost_model_version')
                         in ('physical-work-v1', 'execution-work-v1', 'execution-work-v2')
                         else COST_MODEL_VERSION if model_stats.get('version') == 1 else MODEL)
        problem.update(cost_model_version=model_version,
            statistics_fingerprint=provenance['statistics_sha256'],
            statistics_schema_version=raw['statistics'].get('selection_statistics', {}).get('version'))
        _save(root / 'plans/prepared.json', prepared)
        _save(root / 'estimated/costs.json', costs)
        _save(root / 'estimated/problem.json', problem)
        _save(root / 'estimated/model-provenance.json', {**provenance, 'cost_unit': problem['cost_unit'],
            'cost_model_version': problem['cost_model_version'],
            'coverage_summary': problem['coverage_summary'],
            'source_cardinalities': 'fresh current-probe export from owned index-free baseline clone',
            'derived_cardinalities': 'metadata estimates for hypothetical native candidates',
            'problem_sha256': _sha(root / 'estimated/problem.json')})

    stages.run('price', {}, ['plans/prepared.json', 'estimated/costs.json',
        'estimated/cost-statistics.json',
        'estimated/problem.json', 'estimated/model-provenance.json',
        'estimated/metadata-input.json', 'estimated/metadata-output.json'], price)
    verify_source()
    if snapshot(base) != [tuple(row) for row in _read(root / 'prepare/base-db-snapshot.json')]:
        raise ValueError('Metadata preparation changed the owned baseline database')
    for guard in guards.values():
        guard.verify(full=True)
    return {'version': VERSION, 'root': str(root), 'database': str(database),
        'source_snapshot': context['source_snapshot'], 'baseline_database': str(base),
        'baseline_snapshot': _read(root / 'prepare/base-db-snapshot.json'),
        'enumeration': str(enumeration_path), 'schema': str(schema), 'statistics': str(statistics),
        'native_enumeration': str(root / 'plans/native-enumeration.json'),
        'problem': str(root / 'estimated/problem.json'), 'engine_digest': guards['engine'].digest,
        'probe_digest': guards['probe'].digest, 'enumerator_digest': guards['enumerator'].digest,
        'rewrite_probe_digest': guards['rewrite_probe'].digest, 'budgets': budgets,
        'history': str(history), 'history_sha256': context['history_sha256'],
        'history_metadata': job['history_metadata'], 'query_count': len(job['queries']),
        'candidate_count': len(native['candidates']), 'preparation_session': str(session)}
