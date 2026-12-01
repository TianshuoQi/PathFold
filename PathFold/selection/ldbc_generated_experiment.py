"""Generate, independently price, and select views for fully literal BI history.

History construction has already bound every parameter. Selection sees one
ordinary Cypher query per exact SQL string, with its integer request count.
Implicit rewrites, database execution, and measured times are not inputs here.
Online producer/consumer requests require an explicit opt-in and independently
validated complete SET work; source SELECTs never stand in for online updates.
"""
from __future__ import annotations

import argparse
import ast
import copy
from fractions import Fraction
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
from types import SimpleNamespace

import yaml

from myscripts.enumerate_bi_history import (
    annotate_workload, cypher_tokens, prepare, validate_candidate_parameter_independence,
)
from myscripts.index_candidate_refinements import assign_candidate_ids, refine_candidates
from myscripts.index_native_materialization import physical_source_enumeration
from myscripts.index_native_cost_catalog import hypothetical_native_catalog
from myscripts.estimate_joint_index_plans import map_queries
from myscripts.measure_index_runtime import EngineGuard
from .budget import admit, estimate_candidates, POLICY as STORAGE_POLICY
from .check_automatic_rewrites import declared_base_schema
from .generate_rewrites import generate as generate_rewrites
from . import generated_costs
from .regenerate_candidate_inputs import add_metadata_reserve, RESERVE_POLICY
from .select import METHODS, digest, save, solve_budgets
from .native_capabilities import (MANIFEST_GATE, SCOPE_KEYS, GATE_ARTIFACTS, registration_input,
    registration_decisions, eligible_enumeration, verify_generation_gate)


VERSION = 'ldbc-fully-literal-generated-selection-v1'
BUDGETS = (0, 128000000, 500000000, 1000000000, 2000000000, 4000000000, 8000000000)
REQUESTS = 100000
DEFAULT_ROOT = Path(__file__).resolve().parent / 'runs/ldbc-bi-filter-selection-v1-2026-11-06'
DEVELOPMENT_ONLY_IMPLEMENTATIONS = {'selection/normalize_owned_baseline.py'}


def read(path):
    return json.loads(Path(path).read_text())


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def production_implementation_paths(repository):
    """Pin all existing implementation modules except one unrelated utility.

    Baseline normalization is an independently recorded, standalone database
    preparation command. It neither generates nor prices/selects views. Its
    source can evolve during these read-only production stages, while supplied
    schema/statistics/constraint evidence remain immutable experiment inputs.
    Fail closed if any pinned module starts importing that utility.
    """
    result = sorted(path for folder in ('selection', 'myscripts')
                    for path in (repository / folder).glob('*.py')
                    if path.relative_to(repository).as_posix() not in DEVELOPMENT_ONLY_IMPLEMENTATIONS)
    for path in result:
        for node in ast.walk(ast.parse(path.read_text(), filename=str(path))):
            names = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ''] + [alias.name for alias in node.names]
            if any('normalize_owned_baseline' in name.split('.') for name in names):
                raise ValueError('Production code now imports excluded baseline normalization: ' + str(path))
    return result


CATALOG_DISAGREES = 3


def run_forked(function):
    """Start function in a forked child; the returned join raises its failure.

    Joining twice is harmless. The child shares the parent's memory snapshot
    and communicates only through the files it writes and its exit status.
    """
    import traceback
    pid = os.fork()
    if pid == 0:
        status = 1
        try:
            status = function()
        except BaseException:  # noqa: BLE001 - reported through the exit status
            traceback.print_exc()
        finally:
            os._exit(status)
    state = {}

    def join():
        if 'status' not in state:
            state['status'] = os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])
        if state['status'] == CATALOG_DISAGREES:
            raise ValueError('Generated native definitions and hypothetical catalog disagree')
        if state['status'] != 0:
            raise RuntimeError('Final hypothetical catalog check failed; see the log above')
    return join


def save_unchanged(path, value):
    path = Path(path)
    if path.exists() and read(path) != value:
        raise ValueError('Existing experiment artifact changed: ' + str(path))
    if not path.exists():
        save(path, value)


PLAN_ADMISSION_ARTIFACTS = ('plans/selection-enumeration.json',
    'plans/selection-storage.json', 'plans/complete-plan-admission.json')


def verify_complete_plan_admission(source, manifest, generation=None, problem=None):
    """Recheck the cost-independent role projection before pricing or deployment.

    The full registered catalog, source prices and generated Usage indices stay
    immutable. Only candidates with a supplied complete-plan role or its build
    dependencies enter the common mathematical pool. Missing roles are visible
    generation limitations, never an assertion of zero benefit for all rewrites.
    """
    from .complete_plan_admission import VERSION, admit_complete_plan_candidates
    source = Path(source)
    paths = [source / name for name in PLAN_ADMISSION_ARTIFACTS]
    declared = manifest.get('complete_plan_candidate_gate')
    if not declared and not any(path.exists() for path in paths):
        return dict(enumeration=source / 'plans/native-enumeration.json',
                    storage=source / 'catalog/completed.json', report=None)
    if declared != VERSION or not all(path.is_file() for path in paths):
        raise ValueError('Complete-plan candidate admission declaration or artifacts are missing')
    expected = admit_complete_plan_candidates(read(source / 'plans/native-enumeration.json'),
        read(source / 'plans/prepared.json'), read(source / 'catalog/completed.json'))
    actual = tuple(read(path) for path in paths)
    if any(digest(left) != digest(right) for left, right in zip(actual, expected)):
        raise ValueError('Complete-plan candidate admission differs from the original generated roles')
    if generation is not None:
        if any(generation.get('artifact_sha256', {}).get(str(path)) != sha(path) for path in paths):
            raise ValueError('Complete-plan candidate admission artifacts are not frozen in generation')
        if generation.get('selectable_candidate_count') != len(actual[0]['candidates']):
            raise ValueError('Generation selectable candidate count differs from complete-plan admission')
    if problem is not None:
        expected_ids = [row['id'] for row in actual[0]['candidates']]
        if [row['id'] for row in problem.get('candidates', [])] != expected_ids:
            raise ValueError('Mathematical candidate pool differs from complete-plan admission')
        storage = actual[1]['storage']
        if any(Fraction(str(row['size_bytes'])) != storage[row['id']]['value']
               for row in problem['candidates']):
            raise ValueError('Mathematical candidate prices differ from the unchanged source prices')
    return dict(enumeration=paths[0], storage=paths[1], report=paths[2])


def native_definition_comparison(catalog, native, builds):
    """Compare complete definitions in their persisted JSON representation.

    Native rendering uses tuples for ordered typed branch labels. Persisting
    these definitions represents the tuples as JSON arrays; loading them must
    not make an otherwise identical catalog disagree. Canonical JSON retains
    every field, scalar value and array order, including DDL/FILL command order.
    """
    checks = {}
    for name, generated, hypothetical in (
            ('builds', builds, catalog['builds']),
            ('candidates', native['candidates'], catalog['enumeration']['candidates'])):
        expected, actual = digest(generated), digest(hypothetical)
        checks[name] = dict(generated_sha256=expected, hypothetical_sha256=actual,
                            equal=expected == actual)
    return dict(status='passed' if not catalog['failures'] and
                all(check['equal'] for check in checks.values()) else 'mismatch',
                comparison='complete_canonical_json_definitions', checks=checks,
                catalog_failures=copy.deepcopy(catalog['failures']))


def query_id(cypher):
    return 'Q-' + hashlib.sha256(cypher.encode()).hexdigest()


def literal_query(query):
    text = query.get('cypher')
    if not isinstance(text, str) or not text.strip():
        raise ValueError('Expected a nonempty complete literal Cypher query')
    if query.get('parameter_types', {}) != {}:
        raise ValueError('Residual parameter declarations are not selection inputs: ' + str(query.get('id')))
    if any(kind == 'parameter' for kind, _ in cypher_tokens(text)):
        raise ValueError('Residual parameter token in complete literal query: ' + str(query.get('id')))
    return text


def positive_count(value):
    if type(value) is not int or value <= 0:
        raise ValueError('History counts must be positive integers')
    return value


def storage_budgets(values):
    """Validate explicit byte budgets before admission, selection and publication."""
    result = tuple(values)
    if (not result or any(type(value) is not int or value < 0 for value in result)
            or tuple(sorted(set(result))) != result):
        raise ValueError('Storage budgets must be distinct, increasing, nonnegative integer bytes')
    return result


def literal_workload(workload, *, expected_requests=REQUESTS):
    """Validate the history builder's exact-SQL aggregation and public weights."""
    result, total = {}, 0
    for row in workload.get('queries', []):
        text = literal_query(row)
        identifier = query_id(text)
        if row.get('id') != identifier or identifier in result:
            raise ValueError('History must aggregate each exact SQL once under its SHA256 query ID')
        count = positive_count(row.get('count'))
        executions = row.get('executions')
        if not isinstance(executions, list) or not executions:
            raise ValueError('Literal history needs its counted execution provenance: ' + identifier)
        seen = set()
        for execution in executions:
            eid = execution.get('id')
            if not isinstance(eid, str) or not eid or eid in seen:
                raise ValueError('Duplicate or missing literal execution identity')
            seen.add(eid)
            if execution.get('parameters', {}) != {} or execution.get('template') != identifier:
                raise ValueError('Literal executions must reference their literal owner without runtime values')
            positive_count(execution.get('count'))
        if sum(e['count'] for e in executions) != count:
            raise ValueError('Literal query count differs from its execution provenance')
        result[identifier], total = copy.deepcopy(row), total + count
    if not result or total != expected_requests:
        raise ValueError('Literal workload request count differs from the frozen design')
    for row in result.values():
        expected = Fraction(row['count'], total)
        value = row.get('frequency_exact', row.get('frequency'))
        if value is None or isinstance(value, bool) or Fraction(str(value)) != expected:
            raise ValueError('Literal workload frequency must equal exact count / total')
    return result


def validate_lineage(workload, lineage, *, require_all_families=True):
    excluded = workload.get('excluded_families', [14, 15])
    if (not isinstance(excluded, list) or any(type(family) is not int or not 1 <= family <= 20
                                             for family in excluded)
            or len(excluded) != len(set(excluded))):
        raise ValueError('Invalid explicit excluded-family policy')
    excluded = set(excluded)
    records, used, families = lineage.get('records', {}), set(), set()
    for query in workload['queries']:
        identifiers = query.get('lineage_ids', [])
        if not identifiers or len(identifiers) != len(set(identifiers)):
            raise ValueError('Literal owners require distinct original-history lineage')
        count = 0
        for identifier in identifiers:
            row = records.get(identifier, {})
            match = re.fullmatch(r'bi([1-9][0-9]*)(?:[a-z]+)?', str(row.get('prototype', '')).lower())
            family = int(match[1]) if match else None
            if family is None or not 1 <= family <= 20 or row.get('family') != 'bi' + str(family) or family in excluded:
                raise ValueError('Missing, invalid, or excluded BI family lineage')
            if (identifier in used or row.get('query_id') != query['id'] or
                    row.get('sql_sha256') != query['id'].removeprefix('Q-')):
                raise ValueError('Literal lineage belongs to another query')
            used.add(identifier)
            families.add(family)
            count += positive_count(row.get('count'))
        if count != query['count']:
            raise ValueError('Literal owner mass differs from its original lineage')
    if used != set(records):
        raise ValueError('Unreferenced original history lineage cannot disappear from selection')
    if require_all_families and families != set(range(1, 21)) - excluded:
        raise ValueError(f'The formal history must retain all {20 - len(excluded)} nonexcluded BI families')


def require_existing_carrier_domain(config):
    """Existing relationships cover their actual endpoint domain only.

    Endpoint uniqueness does not prove a relationship exists for every pair.
    The enumerator can prove a usage's coverage from a mandatory edge or a
    retained upstream carrier. This experiment has no independently validated
    complete-pair carrier contract, so a blanket declaration is inadmissible.
    Derived relationships can allocate a new row for each result pair.
    """
    for carrier in config.get('carriers', []):
        if carrier.get('kind') == 'edge' and carrier.get('covers_all_keys', False) is not False:
            raise ValueError(
                'Existing-edge native carrier ' + str(carrier.get('relationship_type', '<unknown>')) +
                ' requires covers_all_keys=false: endpoint uniqueness does not prove '
                'coverage of every result pair; use a proved carrier domain or derived_edge storage')


def canonical_job(job, workload):
    """Rename only business owners; preserve source DAG and structural proofs."""
    require_existing_carrier_domain(job)
    result = copy.deepcopy(job)
    owners, renamed, seen = literal_workload(workload), {}, set()
    ids = [query.get('id') for query in result.get('queries', [])]
    if len(ids) != len(set(ids)) or any(not isinstance(value, str) or not value for value in ids):
        raise ValueError('Prepared query identities must be unique and nonempty')
    for query in result['queries']:
        text = literal_query(query)
        if query.get('role') == 'computation_source':
            continue
        identifier = query_id(text)
        if identifier not in owners or identifier in seen:
            raise ValueError('Generation inputs must contain each exact history SQL once')
        seen.add(identifier)
        executions = query.get('executions', [])
        if not executions or any(e.get('parameters', {}) != {} or e.get('template') != identifier
                                 for e in executions):
            raise ValueError('Prepared query lost the literal history owner')
        if sum(positive_count(e.get('count')) for e in executions) != owners[identifier]['count']:
            raise ValueError('Prepared query changed the literal request count')
        renamed[query['id']] = identifier
        query['id'] = identifier
        query['literal_query_sha256'] = identifier.removeprefix('Q-')
        query['online_pipeline'] = copy.deepcopy(owners[identifier].get('online_pipeline'))
    if seen != set(owners):
        raise ValueError('Generation omitted a literal history query')
    for query in result['queries']:
        if 'workload_query_ids' in query:
            query['workload_query_ids'] = sorted(renamed.get(value, value) for value in query['workload_query_ids'])
    if len({q['id'] for q in result['queries']}) != len(result['queries']):
        raise ValueError('Canonical business and computation-source identities collide')
    if result.get('history_metadata', {}).get('candidate_generation_allowed') is not True:
        raise ValueError('Use ordinary literal templates, not execution-only specialized history')
    result['history_metadata'].update(literal_query_owner_policy='exact_Cypher_SHA256',
        selection_input='complete_literal_query_and_count', runtime_parameters=False)
    return result


def online_commands(job):
    """Bind the original ordered updates to their declared source provenance."""
    sources = {}
    for query in job['queries']:
        if query.get('role') == 'computation_source':
            name = query.get('computation_source_id')
            if not name or name in sources:
                raise ValueError('Online producer source identities must be unique')
            sources[name] = query
    result = {}
    for query in job['queries']:
        if query.get('role') == 'computation_source' or not query.get('online_pipeline'):
            continue
        pipeline = query['online_pipeline']
        order = pipeline.get('execution_order', [])
        if (pipeline.get('full_request_requires_online_updates') is not True or len(order) < 2 or
                order[-1].get('role') != 'consumer' or order[-1].get('cypher') != query['cypher'] or
                order[-1].get('sha256') != hashlib.sha256(query['cypher'].encode()).hexdigest()):
            raise ValueError('Online pipeline must end in its complete original literal consumer')
        commands, seen = [], set()
        for command in order[:-1]:
            identifier = command.get('id')
            source = sources.get(identifier)
            text = literal_query(command)
            if (command.get('role') != 'online_update_producer' or not source or identifier in seen or
                    not set(command.get('depends_on', [])) <= seen or command.get('parameters', {}) != {}):
                raise ValueError('Online producer order or source provenance is incomplete')
            expected = hashlib.sha256(text.encode()).hexdigest()
            declaration = source.get('provenance', {}).get('declaration', {})
            if command.get('sha256') != expected or declaration.get('sha256') != expected:
                raise ValueError('Online producer must be the original SET text, not its normalized SELECT')
            if (not command.get('writes') or command['writes'] !=
                    source.get('computation_source_spec', {}).get('catalog_projections')):
                raise ValueError('Online producer write contract differs from its declared source')
            seen.add(identifier)
            commands.append(dict(copy.deepcopy(command), source_query_id=source['id']))
        if {row['source_query_id'] for row in commands} != set(query.get('computation_source_query_ids', [])):
            raise ValueError('Online pipeline must retain every original producer exactly once per request')
        result[query['id']] = commands
    return result


def augmented_schema(job, source_schema):
    """Keep raw source metadata; create only declared online property types."""
    result = declared_base_schema({'input': job}, source_schema)
    additions = []
    before = {edge['type_name']: edge for edge in source_schema['schema'].get('edge_types', [])}
    for edge in result['schema'].get('edge_types', []):
        existing = {p['property_name'] for p in before[edge['type_name']].get('properties', [])}
        for prop in edge.get('properties', []):
            if prop['property_name'] not in existing:
                additions.append(dict(relationship_type=edge['type_name'], property=copy.deepcopy(prop)))
    return result, dict(scope='declared_online_producer_output_types_only', properties=additions,
        source_values_populated=False, source_database_changed=False,
        source_statistics_changed=False, baseline_and_all_methods_share_declarations=True,
        enumerator_schema='raw source schema; sourceCatalog adds the same types after validating producer DAG')


def maintenance_jobs(commands):
    """Check distinct original SET texts once; this is not request pricing."""
    jobs = {}
    for ordered in commands.values():
        for command in ordered:
            text = literal_query(command)
            identifier = 'maintenance:' + hashlib.sha256(text.encode()).hexdigest()
            jobs[identifier] = dict(id=identifier, cypher=text, parameter_types={},
                allow_property_updates=True, execution_plan=False)
    return [jobs[key] for key in sorted(jobs)]


def maintenance_dependencies(jobs, builds, raw):
    """Read typed binder decisions; never infer dependencies from Cypher text."""
    fills = generated_costs.catalog_fills(builds)
    registered = raw.get('registered_catalog_entries', [])
    if (raw.get('complete') is not True or raw.get('executes_queries') is not False or
            raw.get('executes_fills') is not False or raw.get('uses_fill_rewriter') is not False or
            raw.get('implicit_rewrite_disabled') is not True or 'database_path' in raw or
            raw.get('catalog_fills') != fills or not isinstance(registered, list) or
            any(not isinstance(value, str) or not value for value in registered) or
            len(registered) != len(set(registered)) or len(registered) < len(fills) or
            (not fills and registered)):
        raise ValueError('Maintenance gate did not inspect the complete metadata-only FILL catalog')
    rows = raw.get('queries', [])
    expected = {job['id'] for job in jobs}
    if (not jobs or len(expected) != len(jobs) or len(rows) != len(jobs) or
            {row.get('id') for row in rows} != expected):
        raise ValueError('Maintenance gate must check every original online producer')
    owners = {}
    for cid, build in builds.items():
        if not build.get('branches'):
            raise ValueError('Native FILL lacks typed ownership metadata: ' + cid)
        for branch in build['branches']:
            columns = list(branch['value_columns'])
            if branch.get('presence_column') is not None:
                columns.append(branch['presence_column'])
            key = (branch['target'], tuple(columns))
            if branch['fill'] not in fills or (key in owners and owners[key] != cid):
                raise ValueError('Native FILL ownership is missing or ambiguous')
            owners[key] = cid
    rejected, evidence = {}, []
    for row in rows:
        dependencies = row.get('property_update_maintenance_dependencies')
        independent = row.get('no_dependent_fill_maintenance')
        if not isinstance(dependencies, list) or type(independent) is not bool or independent != (not dependencies):
            raise ValueError('Original SET lacks a consistent maintenance decision: ' + row['id'])
        if dependencies:
            if row.get('ok') is not False or not row.get('error'):
                raise ValueError('Dependent SET must not report successful independent pricing')
        elif (row.get('ok') is not True or row.get('has_property_updates') is not True or
                row.get('allow_property_updates') is not True or
                row.get('logical_plan_stage') != 'before_optimizer' or
                row.get('property_update_cost_contract') != 'scalar_updates_without_dependent_fill_maintenance'):
            raise ValueError('Original SET did not complete the maintenance-only metadata check: ' + row['id'])
        for dependency in dependencies:
            target, columns = dependency.get('target_table'), dependency.get('target_columns')
            if (dependency.get('index_name') not in registered or
                    dependency.get('dependency_status') not in ('dependent', 'unknown') or
                    not isinstance(target, str) or not isinstance(columns, list) or
                    any(not isinstance(column, str) for column in columns) or
                    not isinstance(dependency.get('reason'), str) or not dependency['reason']):
                raise ValueError('Unattributed maintenance dependency cannot be silently discarded')
            # FILL may append private aggregate state columns to its public
            # destination list. Keep every public column and permit only the
            # engine's reserved state namespace as extra ownership metadata.
            # Unrelated public columns must never be silently ignored.
            matches = [cid for (table, public), cid in owners.items()
                       if table == target and len(columns) == len(set(columns))
                       and [name for name in columns if name in public] == list(public)
                       and all(name in public or name.startswith('__neug_fill_state_')
                               for name in columns)]
            if len(matches) != 1:
                raise ValueError('Maintenance dependency does not identify one generated FILL')
            cid = matches[0]
            record = dict(dependency, producer_job_id=row['id'], native_candidate_id=cid)
            rejected.setdefault(cid, []).append(record)
        evidence.append(dict(producer_job_id=row['id'], no_dependent_fill_maintenance=independent,
            inspected_catalog_fills=len(fills), dependency_count=len(dependencies)))
    return rejected, dict(producers=evidence, inspected_catalog_fills_sha256=digest(fills),
        inspected_catalog_fills=len(fills), registered_catalog_entries=registered,
        consumes_costs=False, executes_queries=False, executes_fills=False,
        implicit_rewrite_searches=0, scope='all_original_producers_against_the_complete_candidate_catalog')


def exclude_maintenance_dependencies(enumeration, native, rejected):
    """Remove unsafe definitions and uses without changing query history."""
    by_native = {row['id']: row['enumerated_candidate_id'] for row in native['candidates']}
    if set(rejected) - set(by_native):
        raise ValueError('Unknown native candidate in maintenance rejection')
    candidates = {row['id']: row for row in enumeration['candidates']}
    decisions = {by_native[cid]: dict(status='maintenance_dependent_or_unknown',
        native_candidate_id=cid, evidence=copy.deepcopy(rows)) for cid, rows in rejected.items()}
    if set(decisions) - set(candidates):
        raise ValueError('Native maintenance owner is absent from the enumerated pool')
    retained = set(candidates) - set(decisions)
    while True:
        blocked = {cid: sorted(set(candidates[cid].get('requires', [])) - retained)
                   for cid in retained if set(candidates[cid].get('requires', [])) - retained}
        if not blocked:
            break
        for cid, missing in blocked.items():
            decisions[cid] = dict(status='maintenance_dependency_unavailable', missing_requires=missing)
        retained.difference_update(blocked)
    result = copy.deepcopy(enumeration)
    result['candidates'] = [row for row in result['candidates'] if row['id'] in retained]
    result['uses'] = [row for row in result.get('uses', []) if set(row['candidate_ids']) <= retained]
    if 'conflicts' in result:
        result['conflicts'] = [group for group in result['conflicts'] if set(group) <= retained]
    result.pop('candidate_workload', None)
    return result, dict(input_candidates=len(candidates), retained_candidates=len(retained),
        rejected_candidates=decisions, input_uses=len(enumeration.get('uses', [])),
        retained_uses=len(result['uses']), history_queries_unchanged=result.get('input') == enumeration.get('input'),
        scope='common_workload_catalog_without_online_property_maintenance',
        prices_used=False, runtime_feedback_used=False)


def pipeline_gaps(job, prepared=None):
    """Never let a normalized producer SELECT stand in for an online SET."""
    sources = {q['id']: q for q in job['queries'] if q.get('role') == 'computation_source'}
    gaps = []
    for query in job['queries']:
        if query.get('role') == 'computation_source':
            continue
        required = query.get('computation_source_query_ids', [])
        pipeline = query.get('online_pipeline')
        if not required and not pipeline:
            continue
        gaps.append(dict(query_id=query['id'], code='complete_online_pipeline_not_independently_priced',
            source_ids=copy.deepcopy(required), online_pipeline=copy.deepcopy(pipeline),
            source_provenance={sid: copy.deepcopy(sources.get(sid, {}).get('provenance')) for sid in required},
            reason='The complete request includes online producers and their physical handoff; '
                   'read-only normalized source SELECT work cannot replace SET plus consumer work.',
            baseline_cost=None, retained_in_workload=True, source_select_is_free=False))
    if prepared and prepared.get('unpriced_pipeline_queries'):
        known = {row['query_id'] for row in gaps}
        for qid, value in prepared['unpriced_pipeline_queries'].items():
            if qid not in known:
                gaps.append(dict(query_id=qid, code='generator_unpriced_pipeline', evidence=value,
                                 baseline_cost=None, retained_in_workload=True))
    return gaps


def require_complete_model(problem, workload):
    owners = literal_workload(workload)
    queries = problem.get('queries', [])
    if len(queries) != len(owners) or {q['id'] for q in queries} != set(owners):
        raise ValueError('A formal model must cover every literal history query exactly once')
    for query in queries:
        if Fraction(str(query['frequency'])) != Fraction(owners[query['id']]['count'], REQUESTS):
            raise ValueError('Model changed the frozen literal query frequency')
    policy = problem.get('execution_policy', {})
    if (policy.get('runtime_measurements_used_for_selection') is not False or
            policy.get('implicit_rewrite_is_validation_only') is not True):
        raise ValueError('Selection requires independent generated-plan prices')
    if any(query.get('online_pipeline') for query in workload['queries']):
        if (policy.get('original_online_producers_retained') is not True or
                policy.get('online_property_update_cost_contract') !=
                'scalar_updates_without_dependent_fill_maintenance' or
                policy.get('online_pipeline_scope') not in ('retained_original_producers_consumer_only',
                    'retained_original_commands_complete_set_recipes')):
            raise ValueError('Full request prices must retain original SET producers and prove the maintenance gate')


def metadata_failures(folder):
    """Report existing errors, never convert unsuccessful jobs into prices."""
    failures = []
    for path in sorted(Path(folder).glob('batches/*/result.json')):
        raw = read(path)
        for row in raw.get('queries', []):
            score = row.get('execution_cost', {})
            if row.get('ok') is not True or score.get('supported') is not True:
                failures.append(dict(job_id=row.get('id'), error=row.get('error'),
                    execution_cost=score, evidence=str(path)))
    return failures


def label_capacity_evidence(path, schema_path, statistics_path):
    """Read an unchanged physical-frontier observation, never infer tombstones."""
    proof = read(path)
    if (proof.get('status') != 'verified_opened_database_schema' or
            proof.get('database_snapshot_unchanged') is not True or
            proof.get('source_schema_sha256') != sha(schema_path) or
            proof.get('source_statistics_sha256') != sha(statistics_path) or
            not proof.get('evidence_sha256')):
        raise ValueError('Physical label capacity requires matching read-only source evidence')
    paths = [Path(path).resolve()]
    for filename, expected in proof['evidence_sha256'].items():
        source = Path(filename).resolve()
        if not source.is_file() or sha(source) != expected:
            raise ValueError('Physical label capacity evidence changed: ' + filename)
        paths.append(source)
    capacity = proof.get('native_label_capacity', {})
    output_path = proof.get('probe_output')
    if not isinstance(output_path, str) or output_path not in proof['evidence_sha256']:
        raise ValueError('Physical label capacity omits its read-only probe output')
    output = read(Path(output_path))
    if (output.get('complete') is not True or output.get('prepare_only') is not True or
            output.get('executes_queries') is not False or output.get('queries') != [] or
            output.get('native_label_capacity') != capacity):
        raise ValueError('Physical label capacity differs from its read-only probe output')
    if (capacity.get('source') != 'opened_database_schema' or capacity.get('label_bits') != 8 or
            capacity.get('maximum_edge_label_frontier') != 255):
        raise ValueError('Unknown physical label capacity contract')
    schema = yaml.safe_load(Path(schema_path).read_text())
    schema['native_label_capacity'] = capacity
    from .native_resources import native_resource_contract
    contract = native_resource_contract(schema, {})
    if contract['evidence']['source_active_edge_labels'] != capacity.get('active_edge_labels'):
        raise ValueError('Observed physical labels differ from the supplied source schema')
    return capacity, paths


def require_native_resource_model(problem, schema, builds):
    from .native_resources import apply_native_resources
    if apply_native_resources(problem, schema, builds) != problem:
        raise ValueError('Independent model omits or changes native physical resource constraints')


class Experiment:
    @property
    def budgets(self):
        return storage_budgets(getattr(self.args, 'budgets', BUDGETS))

    def __init__(self, args):
        self.args, self.root = args, args.root.resolve()
        self.source, self.engine = self.root / 'source', args.engine.resolve()
        self.history = args.history_root.resolve()
        self.workload = read(self.history / 'workload.json')
        literal_workload(self.workload)
        validate_lineage(self.workload, read(self.history / 'lineage.json'))
        paths = [self.history / name for name in ('manifest.json', 'history.json', 'workload.json', 'lineage.json')]
        paths += [args.config.resolve(), args.schema.resolve(), args.statistics.resolve(), self.engine / 'snapshot.json']
        materialized_statistics = getattr(args, 'materialized_statistics', None)
        if materialized_statistics is not None:
            paths.append(materialized_statistics.resolve())
        capacity_path = getattr(args, 'native_label_capacity', None)
        capacity = None
        if capacity_path is not None:
            capacity, capacity_paths = label_capacity_evidence(capacity_path, args.schema, args.statistics)
            paths.extend(capacity_paths)
        config = read(args.config)
        require_existing_carrier_domain(config)
        constraint_provenance = config.get('verified_constraint_provenance')
        if constraint_provenance:
            proof_path = Path(constraint_provenance['file']).resolve()
            proof = read(proof_path)
            if (sha(proof_path) != constraint_provenance.get('sha256') or
                    proof.get('status') != 'verified_for_frozen_source_snapshot' or
                    proof.get('statistics_sha256') != sha(args.statistics) or
                    (proof.get('constraints') != config.get('constraints')
                     if 'constraints' in proof else
                     proof.get('constraint') not in config.get('constraints', {}).get('relationships', []))):
                raise ValueError('Declared snapshot constraint lacks matching source-statistics evidence')
            paths.append(proof_path)
            evidence = proof.get('evidence_sha256', {})
            if 'constraints' in proof and not evidence:
                raise ValueError('A constraint bundle must retain its source-validation evidence')
            for name, expected in evidence.items():
                path = Path(name).resolve()
                if not path.is_file() or sha(path) != expected:
                    raise ValueError('Constraint source-validation evidence changed: ' + str(path))
                paths.append(path)
        if read(args.statistics).get('degree_statistics', {}).get('complete') is not True:
            raise ValueError('This BI experiment requires the complete frozen source-statistics export')
        for name in ('profile.json', 'provenance.json'):
            if (self.history / name).is_file():
                paths.append(self.history / name)
        manifest = read(self.history / 'manifest.json')
        template_root = (self.history / manifest.get('root', '.')).resolve()
        for spec in list(manifest['templates'].values()) + list(manifest.get('computation_sources', {}).values()):
            paths.append((template_root / spec['file']).resolve())
            provenance = spec.get('provenance', {})
            if provenance.get('file'):
                paths.append((template_root / provenance['file']).resolve())
        snapshot = read(self.engine / 'snapshot.json')
        if snapshot.get('status') not in ('targeted_regressions_passed', 'passed') or snapshot.get('pending_regressions'):
            raise ValueError('A completed frozen engine snapshot is required')
        for name in ('enumerate_bi_history', 'estimate_index_queries', 'check_index_rewrites', 'libneug.so'):
            path = self.engine / name
            if str(path) not in snapshot.get('files_sha256', {}) or not path.is_file():
                raise ValueError('Frozen engine snapshot omits a required metadata binary: ' + name)
        self.inputs = {str(path): sha(path) for path in paths}
        # Track the actual current Python implementation separately from the
        # frozen C++ snapshot; never pretend new adapter code was in V17.
        repository = Path(__file__).resolve().parents[1]
        implementation = production_implementation_paths(repository)
        self.implementation = {str(path): sha(path) for path in implementation}
        self.manifest = dict(version=VERSION, input_sha256=self.inputs, implementation_sha256=self.implementation,
            engine=str(self.engine), engine_snapshot_sha256=sha(self.engine / 'snapshot.json'),
            budgets_bytes=list(self.budgets), methods=METHODS, request_count=REQUESTS,
            candidate_generation='once_per_unique_complete_literal_query',
            pricing='explicit_generated_complete_requests_with_implicit_rewrite_disabled',
            runtime_measurements_used_for_selection=False, implicit_rewriter_used_for_selection=False,
            previous_model_prices_used=False, metadata_reserve_bytes=args.metadata_reserve_bytes,
            batch_size=args.batch_size, workers=args.workers, timeout_seconds=args.timeout,
            exact_timeout_seconds=args.exact_timeout)
        if materialized_statistics is not None:
            self.manifest['materialized_statistics'] = str(materialized_statistics.resolve())
        self.manifest['retained_online_producers_enabled'] = args.retain_original_producers
        self.manifest['original_producer_prefix_recipes_enabled'] = getattr(args, 'rewrite_original_producer_prefixes', False)
        self.manifest['native_registration_gate'] = MANIFEST_GATE
        from .complete_plan_admission import VERSION as PLAN_ADMISSION_VERSION
        self.manifest['complete_plan_candidate_gate'] = PLAN_ADMISSION_VERSION
        self.manifest['native_resource_capacity_required'] = capacity is not None
        self.manifest['implementation_scope'] = dict(
            policy='all_selection_and_myscripts_top_level_modules_except_standalone_baseline_normalizer',
            excluded=sorted(DEVELOPMENT_ONLY_IMPLEMENTATIONS),
            reason='Independent database preparation utility; no static import from pinned modules. '
                   'Its schema, statistics, and declared constraint evidence are frozen inputs, not code run by selection.')
        target = self.root / 'experiment-manifest.json'
        if target.exists() and read(target) != self.manifest:
            raise ValueError('Experiment inputs or implementation changed; preserve this run and use a fresh root')
        save(target, self.manifest)
        folder = self.source / 'prepare'
        folder.mkdir(parents=True, exist_ok=True)
        for name, path in [('source-schema.yaml', args.schema), ('statistics.json', args.statistics)]:
            destination = folder / name
            if destination.exists() and sha(destination) != sha(path):
                raise ValueError('Prepared source metadata changed: ' + name)
            if not destination.exists():
                shutil.copyfile(path, destination)
        config['schema'] = str(folder / 'source-schema.yaml')
        save_unchanged(folder / 'config.json', config)
        job = prepare(self.history / 'history.json', self.history / 'manifest.json',
                      folder / 'config.json', compact_history=True, specialize_parameters=False)
        self.job = canonical_job(job, self.workload)
        save_unchanged(folder / 'job.json', self.job)
        self.commands = online_commands(self.job)
        save_unchanged(folder / 'online-commands.json', self.commands)
        metadata_schema, schema_evidence = augmented_schema(self.job, yaml.safe_load(args.schema.read_text()))
        if capacity is not None:
            metadata_schema['native_label_capacity'] = copy.deepcopy(capacity)
        target_schema = folder / 'schema.yaml'
        if target_schema.exists() and yaml.safe_load(target_schema.read_text()) != metadata_schema:
            raise ValueError('Existing augmented metadata schema changed')
        if not target_schema.exists():
            target_schema.write_text(yaml.safe_dump(metadata_schema, sort_keys=False))
        schema_evidence.update(source_schema_sha256=sha(folder / 'source-schema.yaml'),
                               metadata_schema_sha256=sha(target_schema))
        save_unchanged(folder / 'schema-declarations.json', schema_evidence)
        self.guards = None

    def verify(self):
        for path, expected in {**self.inputs, **self.implementation}.items():
            if sha(path) != expected:
                raise ValueError('Pinned experiment input changed: ' + path)
        if self.guards:
            for guard in self.guards.values():
                guard.verify(full=True)

    def metadata_environment(self):
        os.environ['LD_LIBRARY_PATH'] = str(self.engine)
        os.environ['NEUG_DISABLE_INDEX_REWRITE'] = '1'
        os.environ['NEUG_CARDINALITY_ESTIMATOR'] = 'selection'
        os.environ.pop('NEUG_INDEX_REWRITE_ALLOW_TARGETS', None)
        if self.guards is None:
            snapshot = read(self.engine / 'snapshot.json')
            for name in ('enumerate_bi_history', 'estimate_index_queries', 'check_index_rewrites', 'libneug.so'):
                path = self.engine / name
                if sha(path) != snapshot['files_sha256'][str(path)]:
                    raise ValueError('Frozen engine binary changed: ' + name)
            self.guards = {name: EngineGuard(self.engine / name) for name in
                           ('enumerate_bi_history', 'estimate_index_queries', 'check_index_rewrites')}
            if any(self.engine / 'libneug.so' not in guard.paths for guard in self.guards.values()):
                raise ValueError('Metadata tools must resolve the frozen shared library')
        return dict(os.environ)

    def preflight(self):
        gaps = pipeline_gaps(self.job)
        result = dict(status='literal_inputs_valid_capabilities_pending' if not gaps else 'blocked_complete_request_capabilities',
            unique_literal_queries=len(self.workload['queries']), request_count=REQUESTS,
            computation_source_queries=sum(q.get('role') == 'computation_source' for q in self.job['queries']),
            residual_parameters=0, gaps=gaps, engine_invocations=0,
            cost_operator_support='not_yet_probed', complete_workload_priced=False)
        save(self.root / 'preflight.json', result)
        save(self.root / 'capability-gaps.json', dict(stage='preflight', gaps=gaps,
            requests_removed=False, missing_costs_replaced=False))
        self.verify()
        return result

    def prepare_statistics(self):
        """Parse prepare/statistics.json once. Every consumer only reads it;
        hypothetical_native_catalog copies the parts it extends."""
        if getattr(self, '_prepare_statistics', None) is None:
            self._prepare_statistics = read(self.source / 'prepare/statistics.json')
        return self._prepare_statistics

    def run_metadata(self, name, request, folder, *, output_name='result.json'):
        environment = self.metadata_environment()
        if name == 'estimate_index_queries':
            request = dict(request, include_statistics_output=False,
                           checkpoint_every=request.get('checkpoint_every', 64))
        save(folder / 'input.json', request)
        started = time.monotonic()
        with (folder / 'probe.log').open('w') as log:
            subprocess.run([str(self.engine / name), str(folder / 'input.json'), str(folder / output_name)],
                env=environment, stdout=log, stderr=subprocess.STDOUT, check=True, timeout=self.args.timeout)
        result = read(folder / output_name)
        save(folder / 'completed.json', dict(seconds=time.monotonic() - started,
            engine_digest=self.guards[name].digest, input_sha256=sha(folder / 'input.json'),
            result_file=output_name, result_sha256=sha(folder / output_name)))
        return result

    def capability_pool(self, enumeration, estimates):
        """Separate unsupported physical shapes using complete native binding."""
        self.verify()
        folder = self.source / 'native-capabilities'
        admitted, admission = admit(enumeration, estimates, max(self.budgets))
        save(folder / 'budget-admission.json', admission)
        save(folder / 'before-enumeration.json', admitted)
        catalog = hypothetical_native_catalog(admitted,
            yaml.safe_load((self.source / 'prepare/schema.yaml').read_text()),
            self.prepare_statistics(), estimates)
        save(folder / 'native-builds.json', catalog['builds'])
        save(folder / 'native-enumeration.json', catalog['enumeration'])
        if catalog['failures']:
            save(folder / 'rendering-failures.json', catalog['failures'])
            raise ValueError('Physical rendering failed before the complete native capability audit')
        schema = folder / 'schema.yaml'
        schema.write_text(yaml.safe_dump(catalog['schema'], sort_keys=False))
        job = registration_input(catalog['builds'])
        save(folder / 'input.json', job)
        environment = self.metadata_environment()
        # No query is supplied: this tool only binds FILL definitions here.
        # Its normal environment guard still requires rewrite to be enabled.
        environment['NEUG_DISABLE_INDEX_REWRITE'] = '0'
        started = time.monotonic()
        with (folder / 'probe.log').open('w') as log:
            subprocess.run([str(self.engine / 'check_index_rewrites'), '--compile-only',
                '--schema', str(schema), '--input', str(folder / 'input.json'),
                '--output', str(folder / 'result.json')], env=environment,
                stdout=log, stderr=subprocess.STDOUT, check=True, timeout=self.args.timeout)
        failures, audit = registration_decisions(job, read(folder / 'result.json'))
        eligible, evidence = eligible_enumeration(admitted, catalog['enumeration'], failures, audit)
        save(folder / 'eligible-enumeration.json', eligible)
        evidence.update(seconds=time.monotonic() - started,
            artifact_sha256={str(folder / name): sha(folder / name) for name in GATE_ARTIFACTS})
        save(folder / 'completed.json', evidence)
        self.verify()
        return folder / 'eligible-enumeration.json'

    def maintenance_pool(self, enumeration, estimates):
        """Check the full affordable native catalog before composing plans."""
        folder = self.source / 'maintenance'
        admitted, admission = admit(enumeration, estimates, max(self.budgets))
        save(folder / 'budget-admission.json', admission)
        save(folder / 'before-enumeration.json', admitted)
        jobs = maintenance_jobs(self.commands)
        schema = yaml.safe_load((self.source / 'prepare/schema.yaml').read_text())
        statistics = self.prepare_statistics()
        checks = {}

        def inspect(pool, stage):
            catalog = hypothetical_native_catalog(pool, schema, statistics, estimates)
            target = folder / stage
            save(target / 'native-builds.json', catalog['builds'])
            save(target / 'native-enumeration.json', catalog['enumeration'])
            if catalog['failures']:
                save(target / 'capability-failures.json', catalog['failures'])
                raise ValueError('Native catalog capability failures remain; see ' + str(target))
            (target / 'schema.yaml').write_text(yaml.safe_dump(catalog['schema'], sort_keys=False))
            save(target / 'statistics.json', catalog['statistics'])
            request = dict(schema=str(target / 'schema.yaml'), stats_path=str(target / 'statistics.json'),
                catalog_fills=generated_costs.catalog_fills(catalog['builds']), queries=jobs)
            raw = self.run_metadata('estimate_index_queries', request, target)
            rejected, evidence = maintenance_dependencies(jobs, catalog['builds'], raw)
            evidence['input_sha256'] = {str(target / name): sha(target / name) for name in
                ('input.json', 'result.json', 'schema.yaml', 'statistics.json', 'native-builds.json',
                 'native-enumeration.json')}
            save(target / 'maintenance-decision.json', evidence)
            checks[stage] = evidence
            return catalog, rejected

        before, rejected = inspect(admitted, 'unfiltered')
        eligible, audit = exclude_maintenance_dependencies(admitted, before['enumeration'], rejected)
        # Re-register the retained catalog as a whole: safety of a subset is
        # established by the same binder used for final complete-request prices.
        _, still_rejected = inspect(eligible, 'retained')
        if still_rejected:
            save(folder / 'retained-unresolved.json', still_rejected)
            raise ValueError('The retained catalog still needs online maintenance; pricing cannot start')
        path = folder / 'eligible-enumeration.json'
        save(path, eligible)
        audit.update(status='passed', producer_job_ids=[job['id'] for job in jobs], checks=checks,
            eligible_enumeration_sha256=sha(path), budget_admission_sha256=sha(folder / 'budget-admission.json'),
            original_enumeration_preserved=True, producer_elimination_supported=False)
        save(folder / 'completed.json', audit)
        return path

    def validate_refinements(self, enumeration, candidates):
        """Bind every refined source and native FILL without opening a database.

        Zero hypothetical row counts are placeholders for catalog construction
        only. No cost or cardinality from this validation enters selection.
        Independent source storage estimation follows this binding gate.
        """
        folder = self.source / 'refinement-binding'
        schema = yaml.safe_load((self.source / 'prepare/schema.yaml').read_text())
        statistics = self.prepare_statistics()

        # Candidates are independent: each writes its own folder and binds in
        # its own engine process. Forked workers return records in input order.
        def bind(candidate):
            cid = candidate['id']
            target = folder / cid
            record = dict(source_binding='failed', status='failed',
                scope='metadata-only original/physical source binding and native FILL registration',
                executes_queries=False, executes_fills=False, prices_consumed=False,
                source_sha256=digest(candidate['source_query']))
            try:
                single = dict(enumeration, candidates=[candidate], uses=[])
                physical = physical_source_enumeration(single)['candidates'][0]
                placeholder = {cid: dict(estimated_materialized_rows=0,
                    physical_source_query=physical['source_query'],
                    physical_definition_key=physical.get('physical_definition_key'))}
                catalog = hypothetical_native_catalog(single, schema, statistics, placeholder)
                if catalog['failures']:
                    raise ValueError('Native metadata catalog: ' + json.dumps(catalog['failures']))
                target.mkdir(parents=True, exist_ok=True)
                (target / 'schema.yaml').write_text(yaml.safe_dump(catalog['schema'], sort_keys=False))
                save(target / 'statistics.json', catalog['statistics'])
                sources = list(dict.fromkeys([candidate['source_query'], physical['source_query']]))
                fills = generated_costs.catalog_fills(catalog['builds'])
                request = dict(schema=str(target / 'schema.yaml'), stats_path=str(target / 'statistics.json'),
                    catalog_fills=fills, queries=[dict(id=f'{cid}:{index}', cypher=source,
                        parameter_types={}) for index, source in enumerate(sources)])
                raw = self.run_metadata('estimate_index_queries', request, target)
                rows = raw.get('queries', [])
                if (raw.get('complete') is not True or raw.get('executes_queries') is not False
                        or raw.get('executes_fills') is not False
                        or raw.get('implicit_rewrite_disabled') is not True
                        or raw.get('catalog_fills') != fills
                        or len(raw.get('registered_catalog_entries', [])) < len(fills)
                        or [row.get('id') for row in rows] != [row['id'] for row in request['queries']]
                        or any(row.get('ok') is not True for row in rows)):
                    raise ValueError('Independent refinement binding failed: ' + json.dumps([
                        dict(id=row.get('id'), error=row.get('error')) for row in rows]))
                record.update(source_binding='passed', status='metadata_source_and_fill_passed',
                    native_branch_count=len(fills), input_sha256=sha(target / 'input.json'),
                    output_sha256=sha(target / 'result.json'))
            except (ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
                record['error'] = str(error)
            return cid, record

        evidence = dict(map_queries(bind, [(c,) for c in candidates], [0] * len(candidates)))
        save(folder / 'validation.json', evidence)
        return evidence

    def generate(self):
        self.verify()
        if (self.root / 'generation-complete.json').exists():
            raise ValueError('Generation already exists; use its estimate/select stages')
        if (self.source / 'enumeration').exists():
            raise ValueError('Incomplete generation is preserved; use a fresh run root')
        self.metadata_environment()
        started = time.monotonic()
        folder = self.source / 'prepare'
        baseline = dict(schema=str(folder / 'schema.yaml'), stats_path=str(folder / 'statistics.json'),
            queries=[dict(id='baseline:' + q['id'], cypher=q['cypher'], parameter_types={}, wire_columns=True)
                     for q in self.job['queries']], checkpoint_every=64)
        raw = self.run_metadata('estimate_index_queries', baseline, folder / 'baseline')
        expected = {q['id'] for q in baseline['queries']}
        if (raw.get('complete') is not True or raw.get('executes_queries') is not False or
                {q.get('id') for q in raw.get('queries', [])} != expected or
                len(raw.get('queries', [])) != len(expected) or
                any(q.get('ok') is not True for q in raw.get('queries', []))):
            save(self.root / 'capability-gaps.json', dict(stage='baseline_binding',
                gaps=[q for q in raw.get('queries', []) if q.get('ok') is not True],
                complete_workload_priced=False, missing_costs_replaced=False))
            raise ValueError('Original query binding failed; see capability-gaps.json')
        binding_files = [folder / 'baseline/input.json', folder / 'baseline/result.json', folder / 'schema.yaml']
        save(folder / 'baseline-binding.json', dict(metadata_input=str(binding_files[0]),
            metadata_output=str(binding_files[1]), input_sha256={str(p): sha(p) for p in binding_files},
            consumes_only='original wire result columns; no baseline costs'))
        enum_folder = self.source / 'enumeration'
        enumeration = self.run_metadata('enumerate_bi_history', self.job, enum_folder, output_name='raw-result.json')
        enumeration['input'] = copy.deepcopy(self.job)
        assign_candidate_ids(enumeration)
        enumeration = refine_candidates(enumeration, validator=self.validate_refinements)
        annotate_workload(enumeration)
        validate_candidate_parameter_independence(enumeration)
        ids = {c['definition_key']: c['id'] for c in enumeration['candidates']}
        for row in enumeration.get('candidate_workload', []):
            row['candidate_id'] = ids[row['definition_key']]
        save(enum_folder / 'result.json', enumeration)
        estimates = estimate_candidates(enumeration, folder / 'schema.yaml', folder / 'statistics.json',
            self.engine / 'estimate_index_queries', enum_folder / 'budget', timeout=self.args.timeout)
        estimates = add_metadata_reserve(estimates, self.args.metadata_reserve_bytes)
        save(enum_folder / 'budget/storage-estimates.json', estimates)
        composition_input = self.capability_pool(enumeration, estimates)
        if self.commands and self.args.retain_original_producers:
            composition_input = self.maintenance_pool(read(composition_input), estimates)
        limits = self.job['limits']
        generate_rewrites(composition_input, folder / 'schema.yaml', self.source / 'plans',
            max_views=limits['views'], max_plans=limits['max_generated'], max_combinations=limits['max_combinations'],
            baseline_plans=folder / 'baseline-binding.json', budget_bytes=max(self.budgets),
            storage_estimates=estimates, verify_automatic_rewrites=False,
            online_commands=self.commands if self.args.retain_original_producers else None)
        native = read(self.source / 'plans/native-enumeration.json')
        builds = read(self.source / 'plans/native-builds.json')
        capability = read(self.source / 'native-capabilities/completed.json')
        registered_builds = read(self.source / 'native-capabilities/native-builds.json')
        if (set(builds) - set(capability['registered_native_ids']) or
                any(build != registered_builds[cid] for cid, build in builds.items())):
            raise ValueError('Final native definitions differ from the complete registration gate')
        catalog_folder = self.source / 'catalog'

        def final_catalog():
            catalog = hypothetical_native_catalog(read(self.source / 'plans/admitted-enumeration.json'),
                yaml.safe_load((folder / 'schema.yaml').read_text()), self.prepare_statistics(), estimates)
            comparison = native_definition_comparison(catalog, native, builds)
            save(self.source / 'catalog/definition-comparison.json', comparison)
            if comparison['status'] != 'passed':
                save(self.source / 'catalog/failures.json', catalog['failures'])
                return CATALOG_DISAGREES
            catalog_folder.mkdir(parents=True, exist_ok=True)
            (catalog_folder / 'schema.yaml').write_text(yaml.safe_dump(catalog['schema'], sort_keys=False))
            save(catalog_folder / 'statistics.json', catalog['statistics'])
            save(catalog_folder / 'evidence.json', catalog['evidence'])
            return 0

        # The definition comparison and catalog artifacts depend only on the
        # final generated definitions; plan admission below does not read them.
        # Run them in a forked process and join before admission is saved.
        join_catalog = run_forked(final_catalog)
        if self.commands and self.args.retain_original_producers:
            checked = read(self.source / 'maintenance/completed.json')['checks']['retained']
            if checked['inspected_catalog_fills_sha256'] != digest(generated_costs.catalog_fills(builds)):
                join_catalog()
                raise ValueError('Final generated catalog differs from the checked maintenance-independent pool')
        storage = {c['id']: dict(unit='bytes', value=estimates[c['enumerated_candidate_id']]['estimated_bytes'],
            evidence='estimated', is_proven_bound=False, provenance=STORAGE_POLICY + '+' + RESERVE_POLICY)
            for c in native['candidates']}
        save(catalog_folder / 'completed.json', dict(storage=storage, catalog_kind='hypothetical',
            physical_builds=0, builds_sha256=sha(self.source / 'plans/native-builds.json')))
        prepared = read(self.source / 'plans/prepared.json')
        recipe_artifacts = []
        if getattr(self.args, 'rewrite_original_producer_prefixes', False):
            join_catalog()  # recipes read the final catalog schema and statistics
            from .producer_recipes import discover, compose
            recipe_folder = self.source / 'producer-recipes'
            discovered = discover(prepared, builds, catalog_folder / 'schema.yaml',
                catalog_folder / 'statistics.json', self.engine / 'estimate_index_queries',
                recipe_folder, timeout=self.args.timeout)
            save(self.source / 'plans/prepared-before-producer-recipes.json', prepared)
            prepared = compose(prepared, native, discovered)
            save(self.source / 'plans/prepared.json', prepared)
            summary_path = self.source / 'plans/generation-summary.json'
            summary = read(summary_path)
            summary.update(job_count=len(prepared['jobs']), pending_plan_count=len(prepared['pending_plans']),
                online_producer_recipe_version=prepared['online_producer_recipe_version'],
                online_producer_recipe_generation=prepared['online_producer_recipe_generation'])
            save(summary_path, summary)
            recipe_artifacts = [self.source / 'plans/prepared-before-producer-recipes.json',
                                summary_path, *sorted(recipe_folder.glob('*.json'))]
        from .complete_plan_admission import admit_complete_plan_candidates
        selection_inputs = admit_complete_plan_candidates(native, prepared,
                                                          read(catalog_folder / 'completed.json'))
        join_catalog()
        for name, value in zip(PLAN_ADMISSION_ARTIFACTS, selection_inputs):
            save(self.source / name, value)
        gaps = pipeline_gaps(self.job, prepared)
        save(self.root / 'capability-gaps.json', dict(stage='generated', gaps=gaps,
            requests_removed=False, missing_costs_replaced=False))
        artifacts = [self.source / p for p in ('prepare/job.json', 'prepare/schema.yaml',
            'prepare/schema-declarations.json', 'plans/prepared.json',
            'plans/native-enumeration.json', 'plans/native-builds.json', 'plans/budget-admission.json',
            'catalog/schema.yaml', 'catalog/statistics.json', 'catalog/completed.json',
            'catalog/definition-comparison.json')]
        artifacts.extend(recipe_artifacts)
        artifacts.extend(self.source / name for name in PLAN_ADMISSION_ARTIFACTS)
        artifacts.append(self.source / 'native-capabilities/completed.json')
        artifacts.extend(Path(path) for path in capability['artifact_sha256'])
        if self.commands and self.args.retain_original_producers:
            maintenance = read(self.source / 'maintenance/completed.json')
            artifacts.extend(self.source / 'maintenance' / name for name in
                             ('completed.json', 'eligible-enumeration.json', 'budget-admission.json'))
            for check in maintenance['checks'].values():
                artifacts.extend(Path(path) for path in check['input_sha256'])
        result = dict(status='generated_pending_independent_pricing', seconds=time.monotonic() - started,
            query_count=len(self.workload['queries']), candidate_count=len(native['candidates']),
            selectable_candidate_count=len(selection_inputs[0]['candidates']),
            plan_count=len(prepared['pending_plans']), job_count=len(prepared['jobs']), pipeline_gaps=len(gaps),
            implicit_rewrite_searches=0, database_queries=0, executed_fills=0,
            prices_from_generation_used=False, artifact_sha256={str(p): sha(p) for p in artifacts})
        result['native_capability_scope'] = {key: capability[key] for key in SCOPE_KEYS}
        self.verify()
        save(self.root / 'generation-complete.json', result)
        return result

    def require_generation(self):
        record = read(self.root / 'generation-complete.json')
        if record.get('status') != 'generated_pending_independent_pricing':
            raise ValueError('Complete generated-source evidence required')
        verify_generation_gate(self.source, self.manifest, record)
        for path, expected in record['artifact_sha256'].items():
            if sha(path) != expected:
                raise ValueError('Generated source changed: ' + path)
        return verify_complete_plan_admission(self.source, self.manifest, record)

    def estimate(self):
        self.verify()
        selection_inputs = self.require_generation()
        if selection_inputs is None:
            selection_inputs = verify_complete_plan_admission(self.source, self.manifest)
        prepared = read(self.source / 'plans/prepared.json')
        gaps = pipeline_gaps(self.job, prepared)
        if gaps and not getattr(self.args, 'retain_original_producers', False):
            save(self.root / 'capability-gaps.json', dict(stage='estimate_blocked', gaps=gaps,
                requests_removed=False, missing_costs_replaced=False, complete_workload_priced=False))
            raise ValueError('Complete online producer/consumer requests remain unpriced; see capability-gaps.json')
        if gaps:
            if (prepared.get('retained_online_version') != 'retained_original_scalar_set_producers_v1' or
                    set(prepared.get('retained_online_requests', {})) != set(self.commands) or
                    any(prepared['retained_online_requests'][qid].get('original_commands') != commands
                        for qid, commands in self.commands.items())):
                raise ValueError('Generation must preserve the exact original online request ledger')
        self.metadata_environment()
        kwargs = dict(enumeration=selection_inputs['enumeration'], prepared=self.source / 'plans/prepared.json',
            builds=self.source / 'plans/native-builds.json', schema=self.source / 'catalog/schema.yaml',
            statistics=self.source / 'catalog/statistics.json', storage=selection_inputs['storage'],
            engine=self.engine / 'estimate_index_queries', output=self.root / 'estimated',
            workers=self.args.workers, batch_size=self.args.batch_size, timeout=self.args.timeout)
        if self.manifest.get('native_resource_capacity_required'):
            kwargs['resource_schema'] = self.source / 'prepare/schema.yaml'
        if self.manifest.get('materialized_statistics'):
            kwargs['materialized_statistics'] = Path(self.manifest['materialized_statistics'])
            kwargs['pricing_base_schema'] = self.source / 'prepare/schema.yaml'
        try:
            result = generated_costs.estimate(SimpleNamespace(**kwargs))
        except (ValueError, RuntimeError, subprocess.SubprocessError) as error:
            save(self.root / 'capability-gaps.json', dict(stage='independent_estimation', error=str(error),
                gaps=metadata_failures(self.root / 'estimated'), complete_workload_priced=False,
                missing_costs_replaced=False, implicit_or_runtime_prices_used=False))
            raise
        problem = read(self.root / 'estimated/problem.json')
        require_complete_model(problem, self.workload)
        verify_complete_plan_admission(self.source, self.manifest, problem=problem)
        if self.manifest.get('native_resource_capacity_required'):
            require_native_resource_model(problem,
                yaml.safe_load((self.source / 'prepare/schema.yaml').read_text()),
                read(self.source / 'plans/native-builds.json'))
        completed_path = self.root / 'estimated/completed-preparation.json'
        if gaps:
            completed = read(completed_path)
            if (completed.get('unpriced_pipeline_queries') or
                    set(completed.get('retained_online_requests', {})) != set(self.commands) or
                    not completed.get('online_update_cost_evidence')):
                raise ValueError('Full original SET requests lack completed independent pricing evidence')
        self.verify()
        save(self.root / 'estimate-complete.json', dict(result,
            problem_sha256=sha(self.root / 'estimated/problem.json'), request_count=REQUESTS,
            completed_preparation_sha256=sha(completed_path) if completed_path.exists() else None))
        save(self.root / 'capability-gaps.json', dict(stage='independently_priced', gaps=[],
            scope='complete_request_cost_capabilities_only; generation coverage remains separate',
            complete_workload_priced=True, closed_pipeline_query_ids=sorted(self.commands) if gaps else [],
            requests_removed=False, missing_costs_replaced=False, implicit_or_runtime_prices_used=False))
        return result

    def align(self):
        """Keep only priced plans the frozen production rewriter reproduces."""
        from . import automatic_plan_alignment as alignment
        self.verify()
        proof = read(self.root / 'estimate-complete.json')
        problem_path = self.root / 'estimated/problem.json'
        if proof.get('status') != 'passed' or proof.get('problem_sha256') != sha(problem_path):
            raise ValueError('Complete unchanged independent model required for alignment')
        if (self.root / 'aligned').exists():
            raise ValueError('Alignment output exists; use a fresh run root')
        families = {}
        lineage = self.args.history_root / 'lineage.json'
        if lineage.exists():
            records = read(lineage)['records']
            families = {r['query_id']: r['family'] for r in (records if isinstance(records, list) else records.values())}
        catalogs = alignment.Catalogs(read(self.source / 'plans/native-enumeration.json'),
            read(self.source / 'plans/native-builds.json'),
            yaml.safe_load((self.source / 'prepare/schema.yaml').read_text()),
            self.source / 'catalog/statistics.json', self.engine / 'check_index_rewrites',
            self.args.timeout, materialized_pricing=read(problem_path).get('model_provenance', {}).get('materialized_pricing'))
        started = time.monotonic()
        aligned, report = alignment.align(read(problem_path), catalogs, self.root / 'aligned',
                                          workers=self.args.workers, families=families)
        require_complete_model(aligned, self.workload)
        report['input_sha256'] = {str(problem_path): sha(problem_path),
                                  str(self.engine / 'libneug.so'): sha(self.engine / 'libneug.so')}
        save(self.root / 'aligned/problem.json', aligned)
        save(self.root / 'aligned/report.json', report)
        result = dict(status='passed', policy=report['policy'], plans_before=report['plans_before'],
            plans_after=report['plans_after'], catalogs=report['catalogs'], reasons=report['reasons'],
            estimated_problem_sha256=sha(problem_path), problem_sha256=sha(self.root / 'aligned/problem.json'),
            report_sha256=sha(self.root / 'aligned/report.json'), engine=str(self.engine),
            seconds=time.monotonic() - started, executes_queries=False)
        save(self.root / 'align-complete.json', result)
        return result

    def select(self):
        self.verify()
        selection_inputs = self.require_generation()
        if selection_inputs is None:
            selection_inputs = verify_complete_plan_admission(self.source, self.manifest)
        proof = read(self.root / 'estimate-complete.json')
        if proof.get('status') != 'passed' or proof.get('problem_sha256') != sha(self.root / 'estimated/problem.json'):
            raise ValueError('Complete unchanged independent model required for selection')
        if pipeline_gaps(self.job, read(self.source / 'plans/prepared.json')):
            completed_path = self.root / 'estimated/completed-preparation.json'
            if (not getattr(self.args, 'retain_original_producers', False) or
                    proof.get('completed_preparation_sha256') != sha(completed_path) or
                    read(completed_path).get('unpriced_pipeline_queries')):
                raise ValueError('Unpriced pipeline requests cannot be selected as complete workload')
        problem_path = self.root / 'estimated/problem.json'
        if getattr(self.args, 'automatic_rewrite_aligned', False):
            aligned = read(self.root / 'align-complete.json')
            problem_path = self.root / 'aligned/problem.json'
            if (aligned.get('status') != 'passed' or aligned.get('problem_sha256') != sha(problem_path) or
                    aligned.get('estimated_problem_sha256') != proof['problem_sha256']):
                raise ValueError('Aligned problem must derive from the unchanged estimated model')
        problem = read(problem_path)
        require_complete_model(problem, self.workload)
        if problem_path.parent.name == 'estimated':
            verify_complete_plan_admission(self.source, self.manifest, problem=problem)
        if self.manifest.get('native_resource_capacity_required'):
            require_native_resource_model(problem,
                yaml.safe_load((self.source / 'prepare/schema.yaml').read_text()),
                read(self.source / 'plans/native-builds.json'))
        started = time.monotonic()
        enumeration = read(selection_inputs['enumeration'])
        if problem_path.parent.name == 'aligned':
            # Alignment can leave a candidate without any reproduced plan. It
            # has no benefit in the aligned model; record it and keep only the
            # candidates (with their build prerequisites) that remain in plans.
            from .coverage import candidate_coverage
            full = candidate_coverage(problem, enumeration, mapping='exact')
            kept = {row['candidate_id'] for row in full['candidate_roles'] if row['roles']}
            dropped = sorted(row['candidate_id'] for row in full['candidate_roles'] if not row['roles'])
            enumeration = dict(enumeration, candidates=[c for c in enumeration['candidates'] if c['id'] in kept])
            save(self.root / 'aligned/selection-universe.json', dict(
                policy='candidates_without_a_reproduced_plan_are_not_offered',
                kept_count=len(kept), dropped_count=len(dropped), dropped_candidate_ids=dropped))
        rows = solve_budgets(problem, self.budgets, self.root / 'selections', methods=tuple(METHODS),
            workers=1, time_limit=self.args.exact_timeout,
            enumeration=enumeration, universe_mapping='exact')
        expected = {(budget, method) for budget in self.budgets for method in METHODS.values()}
        if len(rows) != len(expected) or {(r['budget_bytes'], r['method']) for r in rows} != expected:
            raise ValueError('Four-method selection did not produce all requested budgets')
        complete = all(r['selection_status'] == 'completed' for r in rows)
        summary = []
        for row in rows:
            decision = self.root / 'selections' / str(row['budget_bytes']) / row['method'] / 'deployment-selection.json'
            selected = sorted(read(decision)['selected']) if row['selection_status'] == 'completed' else None
            summary.append(dict(row, selected=selected,
                                decision=str(decision) if selected is not None else None))
        save(self.root / 'selection-summary.json', summary)
        result = dict(status='passed' if complete else 'incomplete_exact_certificate',
            method_budget_cases=len(rows), results=rows, seconds=time.monotonic() - started,
            problem_sha256=sha(problem_path), request_count=REQUESTS,
            implicit_rewrite_searches=0, database_queries=0, query_timings_used_for_selection=False,
            common_problem=str(problem_path), problem_alignment=(
                'production_automatic_rewrite_reproduced_plans_only'
                if problem_path.parent.name == 'aligned' else 'none'),
            summary=str(self.root / 'selection-summary.json'), summary_sha256=sha(self.root / 'selection-summary.json'),
            optimum_scope='finite independently priced generated plans', development_validation='not_run')
        self.verify()
        save(self.root / 'selection-complete.json', result)
        if not complete:
            raise ValueError('An exact optimum certificate is incomplete; no complete experiment claimed')
        return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--action', required=True, choices=('preflight', 'generate', 'estimate', 'align', 'select', 'all'))
    parser.add_argument('--root', type=Path, required=True,
                        help='Explicit experiment directory (beneath PATHFOLD_WORK_DIR when set); no historical queue default')
    for name in ('history-root', 'config', 'schema', 'statistics', 'engine'):
        parser.add_argument('--' + name, type=Path, required=True)
    parser.add_argument('--workers', type=int, default=4)
    parser.add_argument('--batch-size', type=int, default=64)
    parser.add_argument('--timeout', type=float, default=1800)
    parser.add_argument('--exact-timeout', type=float, default=3600)
    parser.add_argument('--metadata-reserve-bytes', type=int, default=16384)
    parser.add_argument('--native-label-capacity', type=Path,
                        help='Verified read-only physical label-frontier evidence for common deployment constraints')
    parser.add_argument('--budgets', type=int, nargs='+', default=BUDGETS,
                        help='Increasing storage budgets in bytes; defaults include 0.5, 1, 2, 4 and 8 GB')
    parser.add_argument('--materialized-statistics', type=Path,
                        help='Read-only statistics export of materialized views on the same graph')
    parser.add_argument('--automatic-rewrite-aligned', action='store_true',
                        help='Select over plans the frozen production rewriter reproduces (align stage output)')
    parser.add_argument('--retain-original-producers', action='store_true',
                        help='Price original scalar SET producers in every request; requires full-catalog maintenance proof')
    parser.add_argument('--rewrite-original-producer-prefixes', action='store_true',
                        help='Generate and independently price proved read-prefix recipes while retaining every original SET')
    args = parser.parse_args(argv)
    try:
        args.budgets = storage_budgets(args.budgets)
    except ValueError as error:
        parser.error(str(error))
    if min(args.workers, args.batch_size, args.timeout, args.exact_timeout) <= 0 or args.metadata_reserve_bytes < 0:
        parser.error('Limits must be positive; metadata reserve must be nonnegative')
    if args.rewrite_original_producer_prefixes and not args.retain_original_producers:
        parser.error('Original producer prefix recipes require --retain-original-producers')
    from .run_storage import configure_environment
    args.root = configure_environment(args.root)
    instance = Experiment(args)
    actions = (('preflight', 'generate', 'estimate') +
               (('align',) if args.automatic_rewrite_aligned else ()) + ('select',)
               if args.action == 'all' else (args.action,))
    for action in actions:
        print(json.dumps(getattr(instance, action)(), ensure_ascii=False), flush=True)


if __name__ == '__main__':
    main()
