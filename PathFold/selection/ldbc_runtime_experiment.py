"""Owned BI deployments and original complete-request validation, after selection.

This driver consumes frozen literal history and selected index sets. It never
produces selection prices, renders a rewritten query, or changes query weights.
It is deliberately separate from the lightweight generator/price/select path.
"""
from __future__ import annotations

import argparse
import copy
from fractions import Fraction
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import time

REPOSITORY = next(path for path in Path(__file__).resolve().parents
                  if (path / 'selection').is_dir() and (path / 'myscripts').is_dir())
if str(REPOSITORY) not in sys.path:
    sys.path.insert(0, str(REPOSITORY))

import yaml

from selection.ldbc_generated_experiment import (REQUESTS, storage_budgets, literal_workload,
    validate_lineage, literal_query, require_complete_model, require_native_resource_model,
    verify_complete_plan_admission, PLAN_ADMISSION_ARTIFACTS)
from selection.native_resources import validate_native_resources
from selection.hetionet_implicit_campaign import database_snapshot, require_snapshot, targets, verify_plan
from selection.hetionet_rewrite_rerun import clone_checked
from selection.run_storage import validate_destination
from selection.indexed import measured
from selection.select import METHODS, save, digest
from myscripts.measure_index_runtime import EngineGuard, allocation_snapshot, allocation_growth, ordered_result
from myscripts.index_runtime_batches import collect_read_jobs, runner_environment, read_progress
from myscripts.statistics_collection_options import canonical_limits, job_fields
from selection.generated_costs import catalog_fills
from selection.native_capabilities import verify_generation_gate
from selection.optimizer import _Problem, evaluate
from selection.selection_evidence import resolve_selection_evidence

VERSION = 'ldbc-original-complete-requests-runtime-v3'
RUNS, WARMUP = 3, 1


def read(path):
    return json.loads(Path(path).read_text())


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def immutable(path, value):
    if Path(path).exists() and read(path) != value:
        raise ValueError('Frozen runtime context changed: ' + str(path))
    save(path, value)


def resolve_benchmark_revision(engine, revision_path):
    """Validate a separate result-serialization runner against its base engine.

    The returned manifest descriptor and input pins belong to measurement only.
    They never replace the engine identity attached to the independent prices.
    Library resolution is checked separately by Experiment.runtime_guard before
    execution; this function only reads and hashes files.
    """
    engine, revision_path = Path(engine).resolve(), Path(revision_path).resolve()
    if not revision_path.is_file():
        raise ValueError('Benchmark revision manifest is missing: ' + str(revision_path))
    try:
        revision = read(revision_path)
    except (OSError, ValueError) as error:
        raise ValueError('Cannot read benchmark revision manifest') from error
    if (not isinstance(revision, dict) or type(revision.get('schema_version')) is not int or
            revision['schema_version'] != 1 or
            revision.get('kind') != 'benchmark_result_serialization_revision_v1' or
            revision.get('status') != 'validated' or
            revision.get('changes_execution_engine') is not False or
            revision.get('changes_query_timer') is not False):
        raise ValueError('Validated serialization-only benchmark revision required')
    pins = {str(revision_path): sha(revision_path)}

    def checked_file(name, expected, label):
        if (not isinstance(name, str) or not name or not Path(name).is_absolute() or
                str(Path(name).resolve()) != name or not Path(name).is_file() or
                not isinstance(expected, str) or re.fullmatch('[0-9a-f]{64}', expected) is None):
            raise ValueError('Benchmark revision requires a canonical file and SHA256: ' + label)
        path = Path(name)
        if sha(path) != expected or name in pins and pins[name] != expected:
            raise ValueError('Benchmark revision file changed: ' + label)
        pins[name] = expected
        return path

    snapshot_path = checked_file(revision.get('base_engine_snapshot'),
        revision.get('base_engine_snapshot_sha256'), 'base_engine_snapshot')
    if snapshot_path != engine / 'snapshot.json':
        raise ValueError('Benchmark revision belongs to another base engine snapshot')
    try:
        snapshot = read(snapshot_path)
    except (OSError, ValueError) as error:
        raise ValueError('Cannot read benchmark revision base engine snapshot') from error
    if (not isinstance(snapshot, dict) or
            snapshot.get('status') not in ('passed', 'targeted_regressions_passed') or
            snapshot.get('pending_regressions') or not isinstance(snapshot.get('files_sha256'), dict)):
        raise ValueError('Benchmark revision requires a completed base engine snapshot')
    files = snapshot['files_sha256']
    parent = engine / 'benchmark_index_queries'
    parent_hash = files.get(str(parent))
    if revision.get('parent_benchmark_sha256') != parent_hash:
        raise ValueError('Benchmark revision parent benchmark differs from the base engine')
    checked_file(str(parent), parent_hash, 'parent_benchmark')
    library = checked_file(revision.get('library'), revision.get('library_sha256'), 'library')
    if library != engine / 'libneug.so' or revision['library_sha256'] != files.get(str(library)):
        raise ValueError('Benchmark revision must use the unchanged base engine library')
    benchmark = checked_file(revision.get('benchmark'), revision.get('benchmark_sha256'), 'benchmark')
    if engine in benchmark.parents or str(benchmark) in files or not os.access(benchmark, os.X_OK):
        raise ValueError('Benchmark revision requires a separate executable outside the base engine')
    checked_file(revision.get('source_patch'), revision.get('source_patch_sha256'), 'source_patch')
    artifacts = revision.get('artifact_sha256')
    if not isinstance(artifacts, dict) or not artifacts:
        raise ValueError('Benchmark revision lacks its validation artifacts')
    for name, expected in artifacts.items():
        checked_file(name, expected, 'validation artifact')
    return dict(revision, revision_manifest=str(revision_path), revision_sha256=pins[str(revision_path)],
                input_sha256=pins)


def require_runtime_paths(root, selection, baseline, source, history):
    if root == selection or any(root == path or root in path.parents or path in root.parents
                                for path in (baseline, source, history)):
        raise ValueError('Runtime artifacts must be isolated from all original databases and history inputs')


def normalization_contract(marker_path, baseline, source_ref):
    marker = read(marker_path)
    normalization = marker.get('normalization', {})
    path = Path(normalization.get('evidence', ''))
    if (normalization.get('format_version') != 1 or not path.is_absolute() or
            normalization.get('snapshot_kind') != 'owned_source_clone_after_verified_index_free_checkpoint' or
            not path.is_file() or normalization.get('evidence_sha256') != sha(path)):
        raise ValueError('Normalized baseline marker lacks a completed verified normalization identity')
    complete = read(path)
    zero_fields = ('ready_fill_indexes_before', 'ready_fill_indexes_after', 'workload_query_samples',
                   'workload_queries_executed', 'physical_index_builds', 'index_storage_bytes')
    if (complete.get('status') != 'verified_index_free_normalization' or complete.get('format_version') != 1 or
            complete.get('database') != str(baseline) or complete.get('source') != source_ref['source'] or
            marker.get('source') != source_ref['source'] or
            marker.get('source_snapshot') != source_ref['source_snapshot'] or
            complete.get('source_snapshot') != source_ref['source_snapshot'] or
            marker.get('clone_snapshot') != complete.get('normalized_snapshot') or
            not isinstance(complete.get('normalized_snapshot'), list) or not complete['normalized_snapshot'] or
            normalization.get('original_marker_sha256') != complete.get('original_marker_sha256') or
            any(complete.get(key) is not True for key in ('source_snapshot_unchanged',
                'logical_graph_identity_unchanged', 'schema_and_source_statistics_unchanged')) or
            any(type(complete.get(key)) is not int or complete[key] != 0 for key in zero_fields) or
            not isinstance(complete.get('engine'), str) or not Path(complete['engine']).is_absolute()):
        raise ValueError('Normalized baseline proof does not establish the unchanged index-free source')
    evidence = complete.get('evidence_sha256')
    if not isinstance(evidence, dict) or not evidence:
        raise ValueError('Normalized baseline proof lacks its independent evidence files')
    for name, expected in evidence.items():
        if sha(name) != expected:
            raise ValueError('Normalization evidence changed: ' + name)
    return complete, path, [Path(name) for name in evidence]


def original_requests(workload):
    owners = literal_workload(workload)
    result = []
    for qid, query in sorted(owners.items()):
        record = dict(id=qid, cypher=query['cypher'], ordered=ordered_result(query['cypher']), export_rows=True)
        pipeline = query.get('online_pipeline')
        if pipeline:
            order = pipeline.get('execution_order', [])
            if (pipeline.get('full_request_requires_online_updates') is not True or len(order) < 2 or
                    order[-1].get('role') != 'consumer' or order[-1].get('cypher') != query['cypher'] or
                    order[-1].get('sha256') != hashlib.sha256(query['cypher'].encode()).hexdigest() or
                    order[-1].get('parameters') or order[-1].get('parameter_types')):
                raise ValueError('Runtime pipeline does not end in the exact original literal consumer')
            seen, commands = set(), []
            for command in order[:-1]:
                text = literal_query(command)
                if (command.get('role') != 'online_update_producer' or not command.get('id') or
                        command['id'] in seen or not set(command.get('depends_on', [])) <= seen or
                        command.get('parameters') or command.get('sha256') != hashlib.sha256(text.encode()).hexdigest() or
                        not command.get('writes')):
                    raise ValueError('Runtime producer text, order, or provenance changed')
                commands.append(text)
                seen.add(command['id'])
            record['online_commands'] = commands
        else:
            record['capture_logical_plan'] = True
        result.append(dict(count=query['count'], request=record))
    return result


def common_schema_commands(workload, schema):
    """Declare original producer outputs identically for every method."""
    writes = {}
    for query in workload['queries']:
        for command in (query.get('online_pipeline') or {}).get('execution_order', [])[:-1]:
            for projection in command.get('writes', []):
                if (projection.get('kind') != 'edge' or projection.get('relationship_type') != 'KNOWS' or
                        not isinstance(projection.get('property'), str) or not projection['property'] or
                        projection.get('type') != 'DOUBLE' or projection.get('key_columns') != [0, 1] or
                        projection.get('value_column') != 2):
                    raise ValueError('Unsupported original online property declaration')
                key = projection['property']
                if key in writes and writes[key] != projection:
                    raise ValueError('Online property declarations conflict')
                writes[key] = projection
    relations = [edge for edge in schema['schema']['edge_types'] if edge['type_name'] == 'KNOWS']
    if len(relations) != 1 or set(writes) & {p['property_name'] for p in relations[0].get('properties', [])}:
        raise ValueError('Normalized base must precede the common online property declarations')
    return ['ALTER TABLE `KNOWS` ADD `' + name.replace('`', '``') + '` DOUBLE;'
            for name in sorted(writes)]


def build_order(selected, enumeration):
    chosen = set(selected)
    if len(chosen) != len(selected):
        raise ValueError('Duplicate selected physical definition')
    candidates = {candidate['id']: candidate for candidate in enumeration['candidates']}
    original = {candidate.get('enumerated_candidate_id', candidate['id']): candidate['id']
                for candidate in candidates.values()}
    if chosen - set(candidates):
        raise ValueError('Selection contains unknown physical definitions')
    ordered, active, done = [], set(), set()

    def visit(cid):
        if cid in active:
            raise ValueError('Cyclic physical definition dependency')
        if cid in done:
            return
        active.add(cid)
        for dependency in sorted(candidates[cid].get('requires', [])):
            dependency = dependency if dependency in candidates else original.get(dependency)
            if dependency not in chosen:
                raise ValueError('Selected catalog omits a required physical definition')
            visit(dependency)
        active.remove(cid)
        done.add(cid)
        ordered.append(cid)

    for cid in sorted(chosen):
        visit(cid)
    return ordered


def validate_deployment_selection(problem, summary, decision):
    """Recheck a frozen case in its admitted model without rerunning selection.

    A full native catalogue may contain definitions outside the mathematical
    pool. Catalogue membership alone therefore cannot authorize deployment.
    Callers may share a model within one attachment check; only a shallow local
    copy's budget changes, so plan validation is not repeated for every method.
    """
    model = problem if isinstance(problem, _Problem) else _Problem(problem)
    budget = summary.get('budget_bytes')
    selected = decision.get('selected')
    if (type(budget) is not int or budget < 0 or not isinstance(selected, list) or
            any(not isinstance(cid, str) or not cid for cid in selected) or
            len(selected) != len(set(selected)) or sorted(selected) != summary.get('selected')):
        raise ValueError('Saved selection differs from its deployment summary')
    if set(selected) - model.positions.keys():
        raise ValueError('Saved selection contains candidates outside the admitted mathematical pool')
    current = copy.copy(model)
    current.budget = Fraction(budget)
    checked = evaluate(current, selected)
    if not checked['feasible']:
        raise ValueError('Saved selection violates its mathematical constraints: ' +
                         '; '.join(checked['violations']))
    for key, expected in checked.items():
        if key not in decision or decision[key] != expected:
            raise ValueError('Frozen deployment certificate differs from its mathematical model: ' + key)
    if decision.get('execution_policy', {}) != model.metadata.get('execution_policy', {}):
        raise ValueError('Frozen deployment execution policy differs from its mathematical model')
    cost = sum((Fraction(row['frequency']) * Fraction(row['cost'])
                for row in checked['query_plans']), Fraction())
    for key, expected in dict(selected_count=len(selected), storage_bytes=checked['size_bytes'],
                              complete_plan_gain=checked['objective'], complete_plan_cost=str(cost)).items():
        if summary.get(key) != expected:
            raise ValueError('Selection summary differs from its mathematical model: ' + key)
    return checked


def storage_record(before, after, builds, selected, *, after_queries=None,
                   control_before=None, control_after=None):
    """Charge per-file peak growth, discounting only observed common growth.

    Source files must have matching initial allocations to receive a credit.
    Newly created view files cannot be credited against original-query writes.
    """
    growth = allocation_growth(before, after)
    final = allocation_growth(before, after if after_queries is None else after_queries)
    peak = {name: max(growth['file_growth_bytes'].get(name, 0),
                      final['file_growth_bytes'].get(name, 0))
            for name in set(growth['file_growth_bytes']) | set(final['file_growth_bytes'])}
    credits = {}
    if control_before is not None and control_after is not None:
        control = allocation_growth(control_before, control_after)
        for name, amount in control['file_growth_bytes'].items():
            if (name not in ('.index-runtime-sandbox', 'neugdb.lock')
                    and name in before and name in control_before
                    and before[name] == control_before[name]):
                credits[name] = min(peak.get(name, 0), amount)
    allowance = sum(4096 * max(1, sum(not command.lstrip().upper().startswith('FILL ')
                    for command in builds[cid]['commands'])) for cid in selected)
    total = sum(peak.values()) - sum(credits.values()) + allowance
    return dict(growth, metadata_allowance_bytes=allowance,
        peak_file_growth_bytes=peak, peak_allocated_growth_bytes=sum(peak.values()),
        original_query_control_credit_bytes=sum(credits.values()),
        original_query_control_file_credits=credits,
        actual_storage_bytes=total if selected else 0,
        index_free_original_workload_growth_bytes=0 if selected else sum(peak.values()),
        policy='per_file_peak_build_and_query_growth_less_matched_original_query_control_plus_4KiB_per_native_DDL',
        measurement_boundary='complete_native_build_and_complete_original_request_samples',
        candidate_build_processes=int(bool(selected)), view_build_cost_in_query_timing=False)


def checked_plan(row, selected_targets):
    result = verify_plan(row, selected_targets, True)
    expected = [branch for branches in selected_targets.values() for branch in branches]
    ready = row.get('ready_fill_indexes', [])
    if len(ready) != len(expected) or len({entry['name'] for entry in ready}) != len(ready):
        raise ValueError('Actual READY inventory is not exactly the selected full catalog')
    used = set()
    for index in ready:
        actual = index['target_columns']
        choices = [i for i, branch in enumerate(expected) if index['table'] == branch['table'] and
                   set(branch['columns']) <= set(actual) and len(actual) == len(set(actual)) and
                   all(name in branch['columns'] or name.startswith('__neug_fill_state_') for name in actual)]
        if len(choices) != 1 or choices[0] in used:
            raise ValueError('READY FILL ownership is ambiguous or duplicates a selected definition')
        used.add(choices[0])
    result['plan_evidence_scope'] = 'separate_diagnostic_prepare_on_opened_catalog; not_cached_execution_pipeline'
    return result


def validate_timing(raw, query, *, baseline=None):
    result = measured(raw, RUNS, WARMUP)
    row = raw['queries'][0]
    if row.get('id') != query['id']:
        raise ValueError('Result belongs to another original query')
    phases = ['warmup'] * WARMUP + ['timed'] * RUNS
    for sample, phase in zip(row['samples'], phases):
        elapsed = sample.get('elapsed_ms')
        if (sample.get('phase') != phase or type(sample.get('row_count')) is not int or sample['row_count'] < 0 or
                type(elapsed) not in (int, float) or not math.isfinite(elapsed) or elapsed < 0 or
                any(not isinstance(sample.get(key), str) or not re.fullmatch('[0-9a-f]{64}', sample[key])
                    for key in ('result_sha256', 'schema_sha256'))):
            raise ValueError('Malformed typed timing sample')
    if (not isinstance(row.get('rows'), list) or len(row['rows']) != result['row_count'] or
            not isinstance(row.get('columns'), list) or not isinstance(row.get('types'), list) or
            len(row['columns']) != len(row['types']) or
            any(not isinstance(values, list) or len(values) != len(row['columns']) for values in row['rows'])):
        raise ValueError('Complete final typed result rows are required')
    if query.get('online_commands'):
        expected = hashlib.sha256(json.dumps(query['online_commands'], separators=(',', ':'), ensure_ascii=False).encode()).hexdigest()
        if (row.get('cost_scope') != 'sequential_complete_request' or row.get('online_commands_sha256') != expected or
                row.get('plan_capture_ok') is not None or query.get('capture_logical_plan')):
            raise ValueError('Online timing must include every original SET and exclude diagnostic capture')
    if baseline is not None and list(result['signature']) != list(baseline['signature']):
        raise ValueError('Full typed result/schema/order differs from the fresh no-index baseline')
    commands = query.get('online_commands', [])
    producer_audit = dict(
        evidence='successful_complete_request_samples_and_runner_sequential_execution_contract',
        command_order_sha256=hashlib.sha256(json.dumps(commands, separators=(',', ':'), ensure_ascii=False).encode()).hexdigest(),
        commands=[dict(position=position, original_command_sha256=hashlib.sha256(command.encode()).hexdigest(),
            successful_warmup_executions=WARMUP, successful_timed_executions=RUNS,
            physical_updated_rows=None) for position, command in enumerate(commands)],
        successful_statement_executions=len(commands) * (RUNS + WARMUP),
        physical_update_count_scope='not_instrumented; statement_success_is_not_a_physical_row_counter')
    return dict(result, samples=copy.deepcopy(row['samples']), rows=copy.deepcopy(row['rows']),
        original_query_sha256=hashlib.sha256(query['cypher'].encode()).hexdigest(),
        ordered=query['ordered'], result_matches_baseline=baseline is not None,
        cost_scope='sequential_complete_request' if query.get('online_commands') else 'original_read_query',
        online_commands=copy.deepcopy(commands), producer_execution_audit=producer_audit)


def validate_executed_plans(row, query):
    """Check actual producer/consumer evidence without inferring index adoption."""
    expected = len(query.get('online_commands', [])) + 1
    if not row.get('samples'):
        raise ValueError('Execution plan evidence requires executed samples')
    for sample in row['samples']:
        plans = sample.get('execution_plans', [])
        if sample.get('execution_plan_source') != 'executed_cache_entry' or len(plans) != expected:
            raise ValueError('Missing executed producer/consumer plan evidence')
        for plan in plans:
            text = plan.get('physical_plan')
            if (not isinstance(text, str) or not text or
                    plan.get('sha256') != hashlib.sha256(text.encode()).hexdigest()):
                raise ValueError('Executed physical plan hash mismatch')


def producer_diagnostic_input(requests, builds, selected, statistics):
    """The full selected catalog and each distinct original command, without execution."""
    candidates = []
    for cid in selected:
        build = builds[cid]
        properties, relations = [], []
        for branch in build['branches']:
            columns = branch['value_columns'] + ([branch['presence_column']] if branch.get('presence_column') else [])
            properties += [dict(table=branch['target'], property=column) for column in columns]
            if any(re.match(r'\s*CREATE\s+REL\s+TABLE\b', ddl, re.I) for ddl in branch['ddl']):
                relations.append(branch['target'])
        candidates.append(dict(id=cid, fills=catalog_fills({cid: build}), properties=properties, relations=relations))
    commands = dict.fromkeys(command for item in requests for command in item['request'].get('online_commands', []))
    queries = [dict(id=hashlib.sha256(command.encode()).hexdigest(), cypher=command,
                    allow_property_updates=True) for command in commands]
    return dict(stats_path=str(statistics), candidates=candidates, queries=queries)


def validate_producer_diagnostics(raw, job):
    """Accept a selected original plan too; a candidate need not win every SET."""
    selected = [candidate['id'] for candidate in job['candidates']]
    if (raw.get('complete') is not True or raw.get('compile_only') is not True or
            raw.get('executes_queries') is not False or raw.get('executes_fills') is not False or
            raw.get('opens_database') is not False or raw.get('simulates_ready') is not True or
            raw.get('stats_path') != job['stats_path'] or raw.get('catalog_candidate_ids') != selected or
            [row.get('id') for row in raw.get('candidates', [])] != selected or
            any(row.get('registered') is not True for row in raw.get('candidates', [])) or
            [row.get('id') for row in raw.get('queries', [])] != [query['id'] for query in job['queries']]):
        raise ValueError('Producer diagnosis did not register exactly the selected catalog without execution')
    results = {}
    for query, row in zip(job['queries'], raw['queries']):
        if (query['id'] != hashlib.sha256(query['cypher'].encode()).hexdigest() or
                row.get('planned') is not True or row.get('has_property_updates') is not True or
                row.get('output_contract_preserved') is not True or
                row.get('logical_plan_stage') != 'execution_preparation' or
                not set(row.get('candidate_ids', [])) <= set(selected) or
                (row.get('automatic_rewrite_success') is not True and row.get('failure_stage') != 'no_index_read')):
            raise ValueError('Independent producer preparation failed or changed the original SET contract')
        setters = [operator for operator in row.get('execution_cost', {}).get('operators', [])
                   if operator.get('type') == 'SET_PROPERTY']
        original_setters = [operator for operator in row.get('baseline_execution_cost', {}).get('operators', [])
                            if operator.get('type') == 'SET_PROPERTY']
        if (not setters or len(setters) != len(original_setters) or
                any(type(operator.get('local_work')) is not int or operator['local_work'] < 0 for operator in setters)):
            raise ValueError('Producer diagnosis omitted the real SET operator cost')
        proof = row.get('property_update_read_prefix_proof')
        if proof is not None:
            # The implicit preparation tool exports the binder's core proof;
            # explicit recipe pricing adds its own command/work fields later.
            # Here the hashed, immutable input and echoed query ID attest text.
            if (proof.get('version') != 1 or proof.get('set_items') != len(setters) or
                    proof.get('catalog_maintenance_independent') is not True or
                    proof.get('identity_rule') != 'same_physical_relationship_one_write_per_group' or
                    proof.get('source_query_sha256') != hashlib.sha256(proof.get('source_query', '').encode()).hexdigest()):
                raise ValueError('Producer winner lacks its exact original-command and retained-write proof')
            owners = [candidate['id'] for candidate in raw['candidates']
                      if proof.get('index_name') in candidate.get('index_entries', [])]
            if (len(owners) != 1 or owners[0] not in row.get('candidate_ids', []) or
                    proof.get('used_native_entries') != [proof.get('index_name')]):
                raise ValueError('Producer proof uses a FILL outside its attested selected candidate')
        results[query['id']] = dict(original_command_sha256=query['id'],
            candidate_ids=row.get('candidate_ids', []),
            index_rewrite_search=row.get('index_rewrite_search'),
            property_update_read_prefix_proof=proof, estimated_set_operators=setters,
            estimated_execution_cost=row['execution_cost'], physical_updated_rows=None,
            plan_evidence_scope='post_timing_metadata_prepare_on_exported_owned_schema_statistics_and_selected_fills; not_cached_execution_pipeline')
    return results


class Experiment:
    def __init__(self, args):
        self.args = args
        self.root, self.selection = args.runtime_root.resolve(), args.selection_root.resolve()
        self.preparation = (args.preparation_root or self.selection).resolve()
        self.engine, self.base = args.engine.resolve(), args.baseline.resolve()
        self.history = (args.history_root or self.selection / 'history').resolve()
        self.workload = read(self.history / 'workload.json')
        validate_lineage(self.workload, read(self.history / 'lineage.json'))
        self.requests = original_requests(self.workload)
        self.source_ref = read(self.preparation / 'source-reference.json')
        require_runtime_paths(self.root, self.selection, self.base,
                              Path(self.source_ref['source']).resolve(), self.history)
        self.normalized, normalization_path, normalization_files = normalization_contract(
            self.base.parent / 'clone-complete.json', self.base, self.source_ref)
        self.base_snapshot = self.normalized['normalized_snapshot']
        self.policy_path = (getattr(args, 'statistics_policy', None) or
                            self.preparation / 'prepare/source-statistics/policy.json').resolve()
        policy = read(self.policy_path)
        self.limits = canonical_limits(policy['limits'])
        self.common_commands = common_schema_commands(self.workload,
            yaml.safe_load((self.preparation / 'prepare/source-statistics/schema.yaml').read_text()))
        snapshot = read(self.engine / 'snapshot.json')
        if snapshot.get('status') not in ('passed', 'targeted_regressions_passed') or snapshot.get('pending_regressions'):
            raise ValueError('Completed frozen runtime engine required')
        self.runner = self.engine / 'benchmark_index_queries'
        for path in (self.runner, self.engine / 'libneug.so', self.engine / 'estimate_index_queries',
                     self.engine / 'check_index_rewrites'):
            if str(path) not in snapshot.get('files_sha256', {}):
                raise ValueError('Runtime binary is outside the completed engine snapshot')
        revision_path = getattr(args, 'benchmark_revision', None)
        self.benchmark_revision = (resolve_benchmark_revision(self.engine, revision_path)
                                   if revision_path is not None else None)
        if self.benchmark_revision is not None:
            self.runner = Path(self.benchmark_revision['benchmark'])
        paths = [Path(__file__), self.history / 'workload.json', self.history / 'lineage.json',
            self.history / 'manifest.json', self.history / 'history.json', self.preparation / 'source-reference.json',
            normalization_path, self.base.parent / 'clone-complete.json',
            self.policy_path,
            self.preparation / 'prepare/source-statistics/schema.yaml', self.preparation / 'prepare/source-statistics/statistics.json',
            self.engine / 'snapshot.json']
        paths += normalization_files
        paths += [REPOSITORY / path for path in ('selection/ldbc_generated_experiment.py',
            'selection/selection_evidence.py',
            'selection/native_resources.py', 'selection/native_capabilities.py',
            'selection/hetionet_implicit_campaign.py', 'selection/hetionet_rewrite_rerun.py', 'selection/indexed.py',
            'myscripts/measure_index_runtime.py', 'myscripts/index_runtime_batches.py',
            'myscripts/statistics_collection_options.py')]
        self.pins = {str(path): sha(path) for path in paths}
        if self.benchmark_revision is not None:
            self.pins.update(self.benchmark_revision['input_sha256'])
        self.config = dict(version=VERSION, input_sha256=self.pins, baseline=str(self.base),
            preparation_root=str(self.preparation), selection_root=str(self.selection),
            engine=str(self.engine), engine_snapshot_sha256=sha(self.engine / 'snapshot.json'),
            baseline_normalization_engine=self.normalized['engine'],
            baseline_normalization_evidence=str(normalization_path),
            runs=RUNS, warmup=WARMUP, request_count=REQUESTS, statistics_collection_limits=self.limits,
            query_timeout_seconds=args.query_timeout, build_timeout_seconds=args.build_timeout,
            max_rows=args.max_rows, common_schema_commands=self.common_commands,
            original_queries_only=True, original_online_producers_retained=True,
            capture_execution_plans=bool(getattr(args, 'capture_execution_plans', False)),
            implicit_rewrite=True, query_timings_used_for_selection=False,
            producer_plan_diagnostics='metadata_only_after_all_timed_samples; same_owned_catalog_and_statistics_policy',
            physical_updated_rows_instrumented=False, inherited_rewrite_diagnostics_disabled=True,
            pipeline_failure_policy='preserve_state_and_refuse_automatic_retry',
            runtime_source_path=str(Path(__file__).resolve()))
        if self.benchmark_revision is not None:
            self.config['benchmark_revision'] = self.benchmark_revision
        immutable(self.root / 'runtime-manifest.json', self.config)
        self.guard = None

    def verify(self, *, external=True):
        for path, expected in self.pins.items():
            if sha(path) != expected:
                raise ValueError('Runtime input changed: ' + path)
        if external:
            require_snapshot(self.base, self.base_snapshot)
            require_snapshot(Path(self.source_ref['source']), self.source_ref['source_snapshot'])
        if self.guard:
            self.guard.verify()

    def runtime_guard(self):
        if self.guard is None:
            os.environ['LD_LIBRARY_PATH'] = str(self.engine)
            snapshot = read(self.engine / 'snapshot.json')
            expected = dict(snapshot['files_sha256'])
            if self.benchmark_revision is not None:
                for name, pinned in self.benchmark_revision['input_sha256'].items():
                    if sha(name) != pinned:
                        raise ValueError('Benchmark revision input changed: ' + name)
                expected[str(self.runner)] = self.benchmark_revision['benchmark_sha256']
            for path in (self.runner, self.engine / 'libneug.so'):
                if sha(path) != expected[str(path)]:
                    raise ValueError('Frozen runtime binary changed')
            guard = EngineGuard(self.runner)
            if self.engine / 'libneug.so' not in guard.paths:
                raise ValueError('Runner does not resolve the frozen library')
            self.guard = guard
        return self.guard

    def batch(self, database, queries, folder, *, commands=(), prepare_only=False, implicit=True, timeout=None):
        """Single attempt, preserving output and unknown mutable state on failure."""
        validate_destination(folder)
        validate_destination(database)
        if (folder / 'input.json').exists():
            raise ValueError('A prior batch attempt exists; it must not be silently repeated: ' + str(folder))
        self.verify()
        guard = self.runtime_guard()
        if commands or any(query.get('online_commands') for query in queries):
            if not (database / '.index-runtime-sandbox').is_file():
                raise ValueError('Writes require an explicitly owned deployment')
        if prepare_only and (commands or any(query.get('online_commands') for query in queries)):
            raise ValueError('Diagnostic preparation cannot execute setup or online stages')
        if any(query.get('online_commands') and query.get('capture_logical_plan') for query in queries):
            raise ValueError('Mutable online timing and diagnostic capture must be separate jobs')
        job = dict(database=str(database), queries=queries, commands=list(commands), prepare_only=prepare_only,
            runs=1 if prepare_only or commands else RUNS, warmup=0 if prepare_only or commands else WARMUP,
            max_rows=self.args.max_rows, **job_fields(self.limits))
        capture_execution = bool(getattr(self.args, 'capture_execution_plans', False)) and not prepare_only
        job['capture_execution_plans'] = capture_execution
        save(folder / 'input.json', job)
        started, status = time.monotonic(), None
        try:
            with (folder / 'runner.log').open('w') as log:
                try:
                    process = subprocess.run([str(self.runner), str(folder / 'input.json'), str(folder / 'output.json')],
                        stdout=log, stderr=subprocess.STDOUT, env=runner_environment(implicit_rewrite=implicit),
                        timeout=timeout or self.args.query_timeout * max(1, len(queries)))
                    status = process.returncode
                except subprocess.TimeoutExpired:
                    status = 'timeout'
            raw = read_progress(folder / 'output.json') or dict(complete=False, queries=[])
            raw['process_status'] = status
            if (raw.get('complete') is not True or status != 0 or
                    canonical_limits(raw.get('statistics_collection_limits')) != self.limits or
                    raw.get('statistics_collection_limits') != self.limits or
                    [row.get('id') for row in raw.get('queries', [])] != [query['id'] for query in queries] or
                    any(row.get('ok') is not True for row in raw.get('queries', []))):
                raise ValueError('Incomplete or failed runtime batch: ' + str(folder))
            if prepare_only and (raw.get('prepare_only') is not True or raw.get('executes_queries') is not False):
                raise ValueError('Consumer diagnostic unexpectedly executed a query')
            if capture_execution:
                for row, query in zip(raw['queries'], queries):
                    validate_executed_plans(row, query)
            return raw
        finally:
            save(folder / 'attempt.json', dict(process_status=status, seconds=time.monotonic() - started,
                input_sha256=sha(folder / 'input.json'), output_sha256=sha(folder / 'output.json')
                if (folder / 'output.json').exists() else None,
                database_snapshot_after=database_snapshot(database), automatic_retry_allowed=False))
            guard.verify()
            self.verify()

    def completed(self, folder):
        path = folder / 'completed.json'
        if not path.exists():
            return None
        record = read(path)
        if record.get('status') != 'passed' or record.get('runtime_context_sha256') != digest(self.config):
            raise ValueError('Completed deployment belongs to another runtime context')
        for name, expected in record['evidence_sha256'].items():
            if sha(name) != expected:
                raise ValueError('Completed deployment evidence changed: ' + name)
        require_snapshot(folder / 'database', record['final_database_snapshot'])
        self.verify()
        return record

    def producer_diagnostics(self, database, folder, builds, selected, ready_rows):
        """Export and prepare only after timing; never execute an extra producer."""
        if (folder / 'source-input.json').exists():
            raise ValueError('A prior producer diagnostic attempt exists: ' + str(folder))
        before = database_snapshot(database)
        inventory = ready_rows[0]['ready_fill_indexes']
        expected_targets = targets(builds, selected)
        for row in ready_rows:
            checked_plan(row, expected_targets)
            if row['ready_fill_indexes'] != inventory:
                raise ValueError('Actual READY catalog changed between consumer preparations')
        folder.mkdir(parents=True, exist_ok=True)
        save(folder / 'catalog.json', dict(selected=list(selected), ready_fill_indexes=inventory,
            selected_builds_sha256=digest({cid: builds[cid] for cid in selected}),
            actual_catalog_evidence='consumer_prepare_on_opened_owned_database',
            database_snapshot_before=before))

        def tool(name, stage, job, arguments):
            self.verify()
            self.runtime_guard()
            binary = self.engine / name
            expected = read(self.engine / 'snapshot.json')['files_sha256'][str(binary)]
            if sha(binary) != expected:
                raise ValueError('Frozen diagnostic binary changed: ' + str(binary))
            guard = EngineGuard(binary)
            if self.engine / 'libneug.so' not in guard.paths:
                raise ValueError('Producer diagnostic does not resolve the frozen library')
            input_path, output_path = folder / (stage + '-input.json'), folder / (stage + '-output.json')
            save(input_path, job)
            started, status = time.monotonic(), None
            try:
                with (folder / (stage + '.log')).open('w') as log:
                    try:
                        process = subprocess.run([str(binary), *arguments(input_path, output_path)],
                            stdout=log, stderr=subprocess.STDOUT, env=runner_environment(implicit_rewrite=True),
                            timeout=self.args.build_timeout)
                        status = process.returncode
                    except subprocess.TimeoutExpired:
                        status = 'timeout'
                if status != 0:
                    raise ValueError('Producer metadata diagnostic failed: ' + stage)
                return read(output_path)
            finally:
                save(folder / (stage + '-attempt.json'), dict(process_status=status,
                    seconds=time.monotonic() - started, input_sha256=sha(input_path),
                    output_sha256=sha(output_path) if output_path.exists() else None,
                    runner_log_sha256=sha(folder / (stage + '.log')),
                    binary_sha256=expected, executes_business_queries=False))
                guard.verify()
                self.verify()

        schema, statistics = folder / 'schema.yaml', folder / 'statistics.json'
        export = tool('estimate_index_queries', 'source',
            dict(database_path=str(database), queries=[], schema_output=str(schema), stats_output=str(statistics),
                 include_statistics_output=False, **job_fields(self.limits)),
            lambda ip, op: [str(ip), str(op)])
        if (export.get('complete') is not True or export.get('source_statistics_only') is not True or
                export.get('executes_queries') is not False or export.get('executes_fills') is not False or
                export.get('queries') != [] or export.get('database_path') != str(database) or
                export.get('statistics_collection_limits') != self.limits or
                export.get('statistics_included') is not False):
            raise ValueError('Producer statistics export violated the read-only empty-query contract')
        require_snapshot(database, before)
        job = producer_diagnostic_input(self.requests, builds, selected, statistics)
        raw = tool('check_index_rewrites', 'prepare', job,
            lambda ip, op: ['--compile-only', '--schema', str(schema), '--input', str(ip), '--output', str(op)])
        queries = validate_producer_diagnostics(raw, job)
        require_snapshot(database, before)
        evidence = [path for path in folder.iterdir() if path.is_file()]
        result = dict(status='passed', queries=queries, selected=list(selected),
            diagnostic_business_executions=0, after_all_timed_samples=True,
            query_timings_used_for_selection=False, opens_owned_database_read_only_for_statistics=True,
            metadata_catalog_scope='only_selected_definitions_attested_by_actual_READY_inventory',
            database_snapshot_after=database_snapshot(database), database_snapshot_unchanged=True,
            evidence_sha256={str(path): sha(path) for path in evidence})
        save(folder / 'completed.json', result)
        return result

    def prepare(self):
        self.verify()
        folder = self.root / 'common'
        if self.completed(folder):
            return read(folder / 'completed.json')
        database = folder / 'database'
        if database.exists():
            raise ValueError('Incomplete common-schema clone cannot be silently resumed')
        validate_destination(database)
        clone_checked(self.base, database, self.base_snapshot)
        probe = dict(id='common-catalog', cypher='RETURN 1 AS ready_check', capture_logical_plan=True)
        raw = self.batch(database, [probe], folder / 'schema', commands=self.common_commands,
                         implicit=False, timeout=self.args.build_timeout)
        capacity = raw.get('native_label_capacity')
        if (not isinstance(capacity, dict) or capacity.get('source') != 'opened_database_schema'):
            raise ValueError('Opened common database did not report its physical label frontier')
        proof = verify_plan(raw['queries'][0], {}, False)
        save(folder / 'catalog-proof.json', dict(proof, ready_fill_indexes=[],
            common_schema_only=True, business_updates_executed=False, fills_executed=False))
        # Normalize the newly declared common columns before any view allocation
        # is measured. Reopening/checkpointing can otherwise grow unrelated base
        # files and incorrectly charge that growth to the first selected view.
        stable = False
        for number in range(1, 4):
            before_checkpoint = allocation_snapshot(database)
            stage = folder / ('checkpoint-' + str(number))
            checkpoint = self.batch(database, [probe], stage,
                commands=['RETURN 1 AS checkpoint_control'], implicit=False,
                timeout=self.args.build_timeout)
            verify_plan(checkpoint['queries'][0], {}, False)
            if checkpoint.get('native_label_capacity') != capacity:
                raise ValueError('Common checkpoint changed physical label capacity')
            after_checkpoint = allocation_snapshot(database)
            growth = allocation_growth(before_checkpoint, after_checkpoint)
            save(stage / 'allocation.json', dict(before=before_checkpoint,
                after=after_checkpoint, growth=growth))
            if growth['allocated_file_growth_bytes'] == 0:
                stable = True
                break
        if not stable:
            raise ValueError('Common index-free checkpoint allocation did not stabilize')
        save(folder / 'allocation.json', allocation_snapshot(database))
        evidence = [folder / name for name in ('clone-complete.json', 'schema/input.json',
            'schema/output.json', 'schema/attempt.json', 'catalog-proof.json', 'allocation.json')]
        evidence += sorted(folder.glob('checkpoint-*/*.json'))
        result = dict(status='passed', runtime_context_sha256=digest(self.config),
            native_label_capacity=capacity,
            final_database_snapshot=database_snapshot(database), common_schema_commands=self.common_commands,
            source_baseline_unchanged=True, original_source_unchanged=True,
            business_queries_executed=0, online_producers_executed=0, fills_executed=0,
            evidence_sha256={str(path): sha(path) for path in evidence})
        self.verify()
        save(folder / 'completed.json', result)
        return result

    def sampling(self, database, folder, selected_targets, oracle, *, builds, selected):
        guard = self.runtime_guard()
        reads = [row for row in self.requests if not row['request'].get('online_commands')]
        pipelines = [row for row in self.requests if row['request'].get('online_commands')]
        observations, failures, producer_diagnostics = {}, [], None
        read_folder = folder / 'readonly'
        if read_folder.exists():
            raise ValueError('A partial read stage cannot be silently repeated')
        read_folder.mkdir(parents=True)
        before = database_snapshot(database)
        entries = [dict(stem=row['request']['id'], query=row['request']) for row in reads]
        raw = collect_read_jobs(self.runner, database, entries, read_folder, batch_size=64,
            runs=RUNS, warmup=WARMUP, max_rows=self.args.max_rows, timeout=self.args.query_timeout,
            guard=guard, resume=False, cache_context=digest([self.config, selected_targets, before]),
            implicit_rewrite=True, statistics_collection_limits=self.limits)
        require_snapshot(database, before)
        for item in reads:
            query, count = item['request'], item['count']
            qid = query['id']
            try:
                observation = validate_timing(raw[qid], query,
                    baseline=None if oracle is None else oracle['queries'][qid])
                observations[qid] = dict(observation, count=count,
                    **checked_plan(raw[qid]['queries'][0], selected_targets))
            except (KeyError, ValueError) as error:
                failures.append(dict(query_id=qid, error=str(error)))
        save(folder / 'readonly-validation.json', dict(status='passed' if not failures else 'failed',
            validated_queries=len(observations), failures=failures, readonly_snapshot_unchanged=True))
        if failures:
            save(folder / 'failed.json', dict(stage='readonly', failures=failures,
                final_database_snapshot=database_snapshot(database), automatic_retry_allowed=False))
            raise ValueError('Original read validation failed; full workload remains incomplete')
        if pipelines:
            diagnostics = [dict(id=row['request']['id'], cypher=row['request']['cypher'],
                                capture_logical_plan=True) for row in pipelines]
            plan_raw = self.batch(database, diagnostics, folder / 'consumer-prepare', prepare_only=True)
            require_snapshot(database, before)
            plans = {row['id']: checked_plan(row, selected_targets) for row in plan_raw['queries']}
            save(folder / 'consumer-plans.json', plans)
            complete_requests = [row['request'] for row in pipelines]
            timed = self.batch(database, complete_requests, folder / 'online-requests')
            records = {row['id']: row for row in timed['queries']}
            for item in pipelines:
                query, count = item['request'], item['count']
                qid = query['id']
                try:
                    single = {**timed, 'queries': [records[qid]]}
                    observation = validate_timing(single, query,
                        baseline=None if oracle is None else oracle['queries'][qid])
                    observations[qid] = dict(observation, count=count, **plans[qid])
                except (KeyError, ValueError) as error:
                    failures.append(dict(query_id=qid, error=str(error)))
            if not failures:
                producer_diagnostics = self.producer_diagnostics(database, folder / 'producer-diagnostics',
                    builds, selected, plan_raw['queries'])
                for item in pipelines:
                    observation = observations[item['request']['id']]
                    observation['producer_diagnostics'] = [producer_diagnostics['queries'][
                        hashlib.sha256(command.encode()).hexdigest()] for command in item['request']['online_commands']]
        expected = {row['request']['id'] for row in self.requests}
        if set(observations) != expected and not failures:
            failures.append(dict(error='Missing original requests', missing=sorted(expected - set(observations))))
        total = sum(Fraction(str(row['median_ms'])) * row['count'] for row in observations.values())
        result = dict(status='passed' if not failures else 'failed', queries=observations, failures=failures,
            validated_queries=len(observations), required_queries=len(expected), request_count=REQUESTS,
            weighted_total_ms=float(total) if not failures else None,
            weighted_total_ms_exact=str(total) if not failures else None,
            result_oracle='fresh_complete_no_index_requests' if oracle is not None else 'fresh_baseline',
            result_encoding='typed_json_with_tagged_ieee_nonfinite_v1',
            query_timings_used_for_selection=False, production_rewrite_input='original_query_and_available_indexes',
            producer_diagnostic_evidence_sha256=producer_diagnostics['evidence_sha256'] if producer_diagnostics else {},
            producer_diagnostic_manifest_sha256=sha(folder / 'producer-diagnostics/completed.json')
                if producer_diagnostics else None,
            producer_diagnostic_business_executions=0,
            final_database_snapshot=database_snapshot(database))
        save(folder / 'validated.json', result)
        if failures:
            raise ValueError('Complete-request result verification failed; see validated.json')
        return result

    def deploy_and_sample(self, selected, folder, *, builds, enumeration, max_budget, oracle):
        previous = self.completed(folder)
        if previous:
            expected_baseline = None if oracle is None else digest({qid: row['signature'] for qid, row in oracle['queries'].items()})
            if (previous.get('selected') != sorted(selected) or
                    previous.get('baseline_signatures_sha256') != expected_baseline):
                raise ValueError('Completed catalog selection or baseline oracle differs')
            return read(folder / 'validated.json')
        if (folder / 'database').exists() or (folder / 'failed.json').exists():
            raise ValueError('Partial mutable deployment is preserved; choose a new runtime root')
        common = self.completed(self.root / 'common')
        if common is None:
            raise ValueError('Common original-query schema is not prepared')
        source_schema = yaml.safe_load((self.preparation / 'prepare/source-statistics/schema.yaml').read_text())
        source_schema['native_label_capacity'] = common['native_label_capacity']
        resource_check = validate_native_resources(selected, source_schema, builds)
        save(folder / 'resource-check.json', resource_check)
        ordered = build_order(selected, enumeration)
        commands = [command for cid in ordered for command in builds[cid]['commands']]
        selected_targets = targets(builds, selected)
        immutable(folder / 'selected.json', dict(selected=sorted(selected), build_order=ordered,
            builds_sha256=digest({cid: builds[cid] for cid in selected}),
            runtime_context_sha256=digest(self.config), original_requests_sha256=digest(self.requests)))
        database = folder / 'database'
        validate_destination(database)
        clone_checked(self.root / 'common/database', database, common['final_database_snapshot'])
        before = allocation_snapshot(database)
        save(folder / 'allocation-before.json', before)
        started = time.monotonic()
        try:
            if commands:
                self.batch(database, [], folder / 'build', commands=commands, implicit=False,
                           timeout=self.args.build_timeout)
            after = allocation_snapshot(database)
            storage = storage_record(before, after, builds, selected)
            save(folder / 'allocation-after-build.json', after)
            save(folder / 'storage.json', storage)
            save(folder / 'build-complete.json', dict(status='passed', selected=sorted(selected),
                commands_sha256=digest(commands), build_seconds=time.monotonic() - started,
                database_snapshot=database_snapshot(database), implicit_rewrite_during_build=False,
                storage=storage))
            if storage['actual_storage_bytes'] > max_budget:
                save(folder / 'budget-stop.json', dict(status='budget_exceeded', max_budget_bytes=max_budget,
                    actual_storage_bytes=storage['actual_storage_bytes'], measurements_started=False))
                raise ValueError('Built catalog exceeds every budget assigned to this index set')
            observation = self.sampling(database, folder, selected_targets, oracle, builds=builds, selected=ordered)
            after_queries = allocation_snapshot(database)
            save(folder / 'allocation-after-queries.json', after_queries)
            control = self.root / 'baseline'
            storage = storage_record(before, after, builds, selected, after_queries=after_queries,
                control_before=read(control / 'allocation-before.json') if selected else None,
                control_after=read(control / 'allocation-after-queries.json') if selected else None)
            save(folder / 'storage.json', storage)
            if storage['actual_storage_bytes'] > max_budget:
                raise ValueError('Catalog storage after complete requests exceeds every assigned budget')
            files = [path for path in folder.rglob('*') if path.is_file() and
                     'database' not in path.relative_to(folder).parts and path != folder / 'completed.json' and
                     path.suffix in ('.json', '.yaml', '.log')]
            self.verify()
            save(folder / 'completed.json', dict(status='passed', selected=sorted(selected),
                runtime_context_sha256=digest(self.config), final_database_snapshot=database_snapshot(database),
                actual_storage_bytes=storage['actual_storage_bytes'], validated_queries=observation['validated_queries'],
                baseline_signatures_sha256=None if oracle is None else
                    digest({qid: row['signature'] for qid, row in oracle['queries'].items()}),
                evidence_sha256={str(path): sha(path) for path in files},
                timing_reuse_scope='same_index_set_history_engine_and_unchanged_final_owned_state'))
            return observation
        except BaseException as error:
            save(folder / 'failed.json', dict(status='failed', error=type(error).__name__ + ': ' + str(error),
                selected=sorted(selected), final_database_snapshot=database_snapshot(database),
                automatic_retry_allowed=False, incomplete_timings_used=False))
            raise

    def baseline(self):
        self.prepare()
        return self.deploy_and_sample([], self.root / 'baseline', builds={},
            enumeration={'candidates': []}, max_budget=0, oracle=None)

    def selection_attachment(self):
        context = resolve_selection_evidence(self.selection, require_selection_complete=True)
        evidence_root, source = context['evidence_root'], context['source_root']
        complete = read(self.selection / 'selection-complete.json')
        generation = read(evidence_root / 'generation-complete.json')
        estimate = read(evidence_root / 'estimate-complete.json')
        manifest = context['parent_manifest']
        capability = verify_generation_gate(source, manifest, generation)
        if (complete.get('status') != 'passed' or estimate.get('status') != 'passed' or
                complete.get('query_timings_used_for_selection') is not False or
                manifest.get('engine_snapshot_sha256') != self.config['engine_snapshot_sha256'] or
                complete.get('problem_sha256') != sha(context['problem_path']) or
                estimate.get('problem_sha256') != (
                    read(evidence_root / 'align-complete.json')['estimated_problem_sha256']
                    if context['problem_path'].parent.name == 'aligned' else complete['problem_sha256'])):
            raise ValueError('Unchanged independent selections using the same frozen engine are required')
        for path, expected_hash in manifest.get('input_sha256', {}).items():
            if Path(path).resolve() == (self.history / 'workload.json').resolve() and expected_hash != sha(path):
                raise ValueError('Selected history identity changed')
        if manifest.get('input_sha256', {}).get(str((self.history / 'workload.json').resolve())) != sha(self.history / 'workload.json'):
            raise ValueError('Runtime history is not the selected complete literal history')
        for path, expected in generation['artifact_sha256'].items():
            if sha(path) != expected:
                raise ValueError('Frozen generation artifact changed: ' + path)
        problem = read(context['problem_path'])
        require_complete_model(problem, self.workload)
        plan_admission = verify_complete_plan_admission(source, manifest,
                                                       generation, problem)
        builds = read(source / 'plans/native-builds.json')
        enumeration = read(source / 'plans/native-enumeration.json')
        storage = read(source / 'catalog/completed.json')['storage']
        if manifest.get('native_resource_capacity_required'):
            resource_schema = yaml.safe_load((source / 'prepare/schema.yaml').read_text())
            require_native_resource_model(problem, resource_schema, builds)
            if resource_schema.get('native_label_capacity') != self.prepare()['native_label_capacity']:
                raise ValueError('Selected physical resource domain differs from the opened common database')
        if capability is not None:
            registered_builds = read(source / 'native-capabilities/native-builds.json')
            if (capability.get('status') != 'passed_explicit_native_capability_gate' or
                    set(builds) - set(capability.get('registered_native_ids', [])) or
                    any(build != registered_builds.get(cid) for cid, build in builds.items())):
                raise ValueError('Selected physical pool differs from the complete native registration audit')
        if any(row['request'].get('online_commands') for row in self.requests):
            gate = read(source / 'maintenance/completed.json')
            retained = gate.get('checks', {}).get('retained', {})
            completed_preparation = evidence_root / 'estimated/completed-preparation.json'
            if (gate.get('status') != 'passed' or
                    retained.get('inspected_catalog_fills_sha256') != digest(catalog_fills(builds)) or
                    not retained.get('producers') or
                    any(row.get('no_dependent_fill_maintenance') is not True for row in retained['producers']) or
                    estimate.get('completed_preparation_sha256') != sha(completed_preparation) or
                    read(completed_preparation).get('unpriced_pipeline_queries')):
                raise ValueError('Selected pool lacks complete retained-SET maintenance and pricing evidence')
        summary_path = self.selection / 'selection-summary.json'
        if complete.get('summary_sha256') != sha(summary_path):
            raise ValueError('Frozen selection summary changed')
        summary = read(summary_path)
        budgets = storage_budgets(manifest['budgets_bytes'])
        expected = {(budget, method) for budget in budgets for method in METHODS.values()}
        if (len(summary) != len(expected) or {(row['budget_bytes'], row['method']) for row in summary} != expected or
                any(row.get('selection_status') != 'completed' for row in summary)):
            raise ValueError('Every declared budget/method selection is required')
        paths = [evidence_root / name for name in ('experiment-manifest.json',
            'generation-complete.json', 'estimate-complete.json', 'estimated/problem.json',
            'source/plans/native-builds.json', 'source/plans/native-enumeration.json', 'source/catalog/completed.json')]
        paths += [self.selection / name for name in ('selection-complete.json', 'selection-summary.json')]
        if manifest.get('native_registration_gate'):
            paths += [source / 'native-capabilities/completed.json',
                      source / 'native-capabilities/native-builds.json']
        if plan_admission['report'] is not None:
            paths.extend(source / name for name in PLAN_ADMISSION_ARTIFACTS)
        if manifest.get('native_resource_capacity_required'):
            paths.append(source / 'prepare/schema.yaml')
        if any(row['request'].get('online_commands') for row in self.requests):
            paths += [source / 'maintenance/completed.json',
                      evidence_root / 'estimated/completed-preparation.json']
        cases = []
        model = _Problem(problem)
        for row in summary:
            path = self.selection / 'selections' / str(row['budget_bytes']) / row['method'] / 'deployment-selection.json'
            decision = read(path)
            checked = validate_deployment_selection(model, row, decision)
            selected = checked['selected']
            if set(selected) - set(builds):
                raise ValueError('Saved selection differs from its deployment certificate')
            build_order(selected, enumeration)
            estimated = sum(storage[cid]['value'] for cid in selected)
            if estimated > row['budget_bytes']:
                raise ValueError('Saved selection violates its estimated budget')
            cases.append(dict(budget_bytes=row['budget_bytes'], method=row['method'], selected=selected,
                estimated_storage_bytes=estimated, configuration_id=digest(selected)[:20]))
            paths.append(path)
        attachment = dict(status='passed', cases=cases, input_sha256={
            **context['evidence_sha256'], **{str(path): sha(path) for path in paths}},
            prices_or_selections_modified=False)
        if context['revision'] is not None:
            attachment['selection_revision'] = dict(
                decision_root=str(self.selection), evidence_root=str(evidence_root),
                manifest_sha256=sha(self.selection / 'selection-revision.json'),
                original_problem_sha256=estimate['problem_sha256'],
                reuses_complete_parent_model=True, inherits_runtime_context=False)
        immutable(self.root / 'selection-attachment.json', attachment)
        return attachment, builds, enumeration

    def measure(self):
        baseline = self.baseline()
        attachment, builds, enumeration = self.selection_attachment()
        groups = {}
        for case in attachment['cases']:
            groups.setdefault(case['configuration_id'], []).append(case)
        for identifier, cases in sorted(groups.items()):
            selected = cases[0]['selected']
            if not selected:
                continue
            try:
                self.deploy_and_sample(selected, self.root / 'configurations' / identifier,
                    builds=builds, enumeration=enumeration,
                    max_budget=max(case['budget_bytes'] for case in cases), oracle=baseline)
            except BaseException:
                self.report()
                raise
            self.report()
        return self.report()

    def report(self):
        self.verify(external=False)
        attachment, _, _ = self.selection_attachment()
        baseline_path = self.root / 'baseline/validated.json'
        baseline = read(baseline_path) if baseline_path.exists() else None
        rows = []
        for case in attachment['cases']:
            folder = self.root / 'configurations' / case['configuration_id'] if case['selected'] else self.root / 'baseline'
            row = dict(case, status='pending', actual_storage_bytes=None, weighted_total_seconds=None)
            if (folder / 'storage.json').exists():
                row['actual_storage_bytes'] = read(folder / 'storage.json')['actual_storage_bytes']
            if row['actual_storage_bytes'] is not None and row['actual_storage_bytes'] > case['budget_bytes']:
                row['status'] = 'actual_budget_exceeded'
            elif (folder / 'completed.json').exists():
                self.completed(folder)
                value = read(folder / 'validated.json')
                if value['status'] != 'passed' or value['validated_queries'] != len(self.requests):
                    raise ValueError('Completed runtime evidence does not cover the complete workload')
                row.update(status='passed', validated_queries=value['validated_queries'],
                    weighted_total_seconds=value['weighted_total_ms'] / 1000,
                    weighted_average_ms=value['weighted_total_ms'] / REQUESTS,
                    speedup=baseline['weighted_total_ms'] / value['weighted_total_ms'] if value['weighted_total_ms'] else None,
                    diagnostic_plan_hits=sum(bool(item.get('plan_mentions_selected_candidates')) for item in value['queries'].values()),
                    successful_online_statement_executions=sum(item.get('producer_execution_audit', {}).get(
                        'successful_statement_executions', 0) for item in value['queries'].values()),
                    physical_updated_rows=None,
                    producer_diagnostic_manifest_sha256=value.get('producer_diagnostic_manifest_sha256'),
                    producer_diagnostic_evidence_sha256=value.get('producer_diagnostic_evidence_sha256', {}))
            elif (folder / 'failed.json').exists():
                row.update(status='failed', error=read(folder / 'failed.json')['error'])
            rows.append(row)
        successful = bool(rows) and all(row['status'] == 'passed' for row in rows)
        result = dict(status='passed' if successful else 'incomplete_or_failed', results=rows,
            baseline_weighted_total_seconds=baseline['weighted_total_ms'] / 1000
                if baseline and baseline.get('status') == 'passed' else None,
            request_count=REQUESTS, unique_literal_queries=len(self.requests), warmup=WARMUP, runs=RUNS,
            timing='frequency_weighted_sum_of_complete_original_request_medians',
            query_timings_used_for_selection=False, prices_modified=False, selections_modified=False,
            plan_evidence=('executed_cache_entry_per_original_statement_and_sample; separate_metadata_diagnostics'
                if self.config.get('capture_execution_plans') else
                'consumer_opened_catalog_prepare_and_post_timing_producer_metadata_prepare; cached_execution_pipeline_not_captured'),
            producer_diagnostic_business_executions=0,
            physical_update_count_scope='not_instrumented; successful_statement_counts_only')
        save(self.root / 'results.json', result)
        lines = ['# LDBC BI original-query runtime validation', '',
            'The full literal history is unchanged. Every query has one warmup and three timed samples. '
            'Every producer/consumer query retains its original SET commands inside each timed request. '
            'Weighted totals simulate 100,000 serial requests; they are not concurrent throughput.', '',
            '| Budget MB | Method | Status | Indexes | Estimated / actual MB | Weighted seconds |',
            '|---:|---|---|---:|---:|---:|']
        for row in rows:
            actual = 'unknown' if row['actual_storage_bytes'] is None else f"{row['actual_storage_bytes']/1e6:.6f}"
            elapsed = 'unavailable' if row['weighted_total_seconds'] is None else f"{row['weighted_total_seconds']:.6f}"
            lines.append(f"| {row['budget_bytes']/1e6:g} | {row['method']} | {row['status']} | {len(row['selected'])} | "
                         f"{row['estimated_storage_bytes']/1e6:.6f} / {actual} | {elapsed} |")
        lines += ['', 'Failed or incomplete cases have no workload timing total. '
            'All warmup and timed typed signatures must agree with the fresh complete no-index baseline. '
            'Consumer plans are diagnostic preparations on the actual opened catalog. '
            'Producer winners are separate metadata preparations after all timed samples, using the owned '
            'database schema/statistics and exactly the selected FILL definitions attested by its READY inventory. ' +
            ('Executed cache-entry physical plans are additionally attached to every original statement sample. '
             if self.config.get('capture_execution_plans') else
             'Those diagnostics execute no extra SET and do not capture the cached physical execution pipeline. ') +
            'Successful SET statement counts are recorded; physical updated-row counts are not instrumented. '
            'Measurements never change generation, prices, or selections.']
        (self.root / 'report.md').write_text('\n'.join(lines) + '\n')
        if successful:
            save(self.root / 'measurement-complete.json', dict(status='passed_correct_query_measurements',
                cases=len(rows), results_sha256=sha(self.root / 'results.json'), runtime_context_sha256=digest(self.config),
                no_runtime_feedback=True))
        return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--selection-root', type=Path, required=True)
    parser.add_argument('--preparation-root', type=Path,
                        help='Source and normalization provenance root; defaults to selection-root')
    parser.add_argument('--runtime-root', type=Path, required=True)
    parser.add_argument('--engine', type=Path, required=True)
    parser.add_argument('--benchmark-revision', type=Path,
                        help='Validated result-serialization benchmark revision using the unchanged engine library')
    parser.add_argument('--baseline', type=Path, required=True)
    parser.add_argument('--history-root', type=Path)
    parser.add_argument('--statistics-policy', type=Path,
                        help='Source-statistics collection limits for the runtime catalog')
    parser.add_argument('--action', choices=('prepare', 'baseline', 'measure', 'report', 'all'), required=True)
    parser.add_argument('--query-timeout', type=float, default=3600)
    parser.add_argument('--build-timeout', type=float, default=3600)
    parser.add_argument('--max-rows', type=int, default=100000)
    parser.add_argument('--capture-execution-plans', action='store_true',
                        help='Record and verify the actual cached physical plan for every SET and consumer sample')
    args = parser.parse_args(argv)
    if args.query_timeout <= 0 or args.build_timeout <= 0 or args.max_rows <= 0:
        parser.error('Timeouts and result cap must be positive')
    from .run_storage import configure_environment
    args.runtime_root = configure_environment(args.runtime_root)
    experiment = Experiment(args)
    if args.action == 'all':
        experiment.prepare()
        experiment.baseline()
        result = experiment.measure()
    else:
        result = getattr(experiment, args.action)()
    print(json.dumps({key: result[key] for key in ('status', 'validated_queries', 'request_count') if key in result}), flush=True)


if __name__ == '__main__':
    main()
