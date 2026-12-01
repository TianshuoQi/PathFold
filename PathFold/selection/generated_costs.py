"""Independent pricing of generated complete plans using supplied metadata.

This module does not open a database, discover implicit rewrites, validate
semantics by execution, or select indexes. FILL source definitions supply
statistics contracts only; the estimator disables all implicit rewrite search.
"""
import argparse
import copy
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
import hashlib
import json
import os
from pathlib import Path
import subprocess
import time

from .estimate import (priced_problem, supplied_cost_job_ids,
                       retained_online_cost_evidence, retained_online_plan_components,
                       ONLINE_UPDATE_COST_CONTRACT)
from .select import digest, save
from myscripts.index_cost_preparation import cost_job, validate
from myscripts.index_execution_work_model import validated_work
from myscripts.measure_index_runtime import EngineGuard


VERSION = 'independent-generated-complete-plan-pricing-v1'


def read(path):
    return json.loads(Path(path).read_text())


def file_hash(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def catalog_fills(builds):
    """Pass definitions, never DDL commands, query plans or measured prices."""
    fills = []
    for cid, build in sorted(builds.items()):
        commands = build.get('commands', [])
        found = [command for command in commands if isinstance(command, str) and command.strip()
                 and command.lstrip().split(None, 1)[0].upper() == 'FILL']
        if not found:
            raise ValueError('Generated catalog entry has no FILL definition: ' + cid)
        fills.extend(found)
    return list(dict.fromkeys(fills))


def complete_jobs(enumeration, prepared):
    queries = {q['id']: q for q in enumeration['input']['queries']}
    jobs = [cost_job({**q, 'id': 'baseline:' + qid, 'wire_columns': True})
            for qid, q in sorted(queries.items())
            if not prepared.get('retained_online_version') or q.get('role') != 'computation_source']
    jobs += [cost_job({**job, 'wire_columns': True}) for job in prepared['jobs']]
    jobs += [cost_job({**job, 'wire_columns': True}) for job in prepared.get('online_producer_jobs', [])]
    if len({job['id'] for job in jobs}) != len(jobs):
        raise ValueError('Duplicate complete-query cost job identity')
    return queries, jobs


def batch_costs(jobs, raw, *, fills=None):
    validate(jobs, raw)
    explicit_recipes = any(job.get('discover_index_rewrite_recipes') is True
                           or 'index_rewrite_recipe' in job for job in jobs)
    if (raw.get('executes_queries') is not False
            or raw.get('uses_fill_rewriter') is not explicit_recipes):
        raise ValueError('Direct plan estimation must not execute queries or use FILL discovery')
    if fills is not None:
        if (raw.get('implicit_rewrite_disabled') is not True or raw.get('executes_fills') is not False
                or raw.get('catalog_fills') != fills or 'database_path' in raw
                or len(raw.get('registered_catalog_entries', [])) < len(fills)):
            raise ValueError('Generated-plan estimator must register source metadata without executing or rewriting')
    records = {row['id']: row for row in raw['queries']}
    result = {}
    for job in jobs:
        row = records[job['id']]
        search = row.get('index_rewrite_search', {})
        if (search.get('compared') is not False or search.get('alternatives') != 0
                or search.get('failures', 0) != 0):
            raise ValueError('An explicit cost job unexpectedly searched implicit rewrites')
        recipe_job = job.get('discover_index_rewrite_recipes') is True or 'index_rewrite_recipe' in job
        if recipe_job and search.get('scope') != 'explicit_complete_set_recipe_no_cost_search':
            raise ValueError('SET recipe estimation must explicitly replay a proof without cost search')
        if row.get('wire_column_source') != 'GResultSchema_alias_contract':
            raise ValueError('Explicit plan lacks its actual output contract')
        result[job['id']] = dict(work=validated_work(row.get('execution_cost'), row.get('logical_plan_stage')),
            cost_unit='estimated_execution_work', wire_columns=row['wire_columns'])
        if job.get('allow_property_updates') is True:
            operators = row.get('execution_cost', {}).get('operators', [])
            updates = [operator for operator in operators if operator.get('type') == 'SET_PROPERTY']
            if (fills is None or row.get('has_property_updates') is not True
                    or row.get('allow_property_updates') is not True
                    or row.get('property_update_cost_contract') != ONLINE_UPDATE_COST_CONTRACT
                    or row.get('no_dependent_fill_maintenance') is not True or not updates
                    or any(type(operator.get('local_work')) is not int or operator['local_work'] < 0
                           for operator in updates)):
                raise ValueError('Original SET cost lacks explicit update work or full-catalog maintenance independence: ' + job['id'])
            result[job['id']]['online_update_cost_evidence'] = dict(
                contract=ONLINE_UPDATE_COST_CONTRACT, has_property_updates=True,
                allow_property_updates=True, no_dependent_fill_maintenance=True,
                cypher_sha256=hashlib.sha256(job['cypher'].encode()).hexdigest(),
                catalog_fills_sha256=digest(fills), set_property_operator_count=len(updates),
                set_property_local_work=sum(operator['local_work'] for operator in updates),
                executes_queries=False, implicit_rewrite_searches=0)
            if job.get('index_rewrite_recipe'):
                from .producer_recipes import validate_recipe_proof
                proof = validate_recipe_proof(job, row, expected=job.get('online_producer_recipe_proof'))
                if (proof['set_operator_count'] != len(updates)
                        or proof['set_local_work'] != sum(operator['local_work'] for operator in updates)):
                    raise ValueError('SET recipe proof differs from actual update work')
                result[job['id']]['online_update_cost_evidence']['read_prefix_proof'] = proof
            elif row.get('property_update_read_prefix_proof'):
                raise ValueError('Original SET unexpectedly applied an unspecified recipe')
        elif row.get('has_property_updates') is True or row.get('allow_property_updates') is True:
            raise ValueError('A read-only cost job unexpectedly contains property updates')
    return result


def completed_preparation(prepared, queries, costs):
    """Resolve generation-time unknown baselines only after complete pricing."""
    expected = supplied_cost_job_ids(queries, prepared)
    if set(costs) != expected:
        raise ValueError('Cannot mark generation baselines priced without the complete cost job set')
    for estimate in costs.values():
        if type(estimate.get('work')) is not int or not 0 <= estimate['work'] < 2**64:
            raise ValueError('A completed cost job lacks its finite execution-work score')
    for job in prepared['jobs']:
        record = prepared.get('job_records', {}).get(job['id'], {})
        original = record.get('baseline_job_id')
        if original is not None:
            if (original not in {row['id'] for row in prepared.get('online_producer_jobs', [])}
                    or costs[job['id']]['wire_columns'] != costs[original]['wire_columns']):
                raise ValueError('Generated SET recipe changed original command output')
            continue
        owner = record.get('owner')
        if owner is not None and costs[job['id']]['wire_columns'] != costs['baseline:' + owner]['wire_columns']:
            raise ValueError('Generated plan changed output contract: ' + job['id'])
    online_evidence = retained_online_cost_evidence(prepared, queries, costs)
    for plan in prepared.get('pending_plans', []):
        retained_online_plan_components(prepared, plan['query_id'], plan)
    result = copy.deepcopy(prepared)
    result['missing_baselines'] = []
    if online_evidence:
        result['online_update_cost_evidence'] = online_evidence
        for qid in online_evidence:
            if qid not in result.get('unpriced_pipeline_queries', {}):
                raise ValueError('Original online request lost its generation-time pending-cost ledger')
            del result['unpriced_pipeline_queries'][qid]
        for plan in result.get('pending_plans', []):
            if plan['query_id'] in online_evidence:
                plan['evidence'].update(maintenance_check_pending=False,
                    property_update_cost_contract=ONLINE_UPDATE_COST_CONTRACT)
    result.setdefault('output_contract', {})['rewritten_output_types'] = 'validated_by_current_metadata_planner'
    return result


def price_batches(batches, price_batch, workers):
    """Keep only the active batch window submitted; stop refilling on error.

    A failed price invalidates the complete problem. Submitting the full queue
    up front made executor shutdown continue hundreds of doomed metadata jobs.
    Already running read-only batches may finish and retain their evidence,
    but their partial prices never become a completed selection problem.
    """
    costs = {}
    remaining = iter(enumerate(batches))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        pending = set()

        def submit_next():
            item = next(remaining, None)
            if item is not None:
                number, chunk = item
                pending.add(pool.submit(price_batch, number, chunk))

        for _ in range(workers):
            submit_next()
        try:
            while pending:
                done, pending = wait(pending, return_when=FIRST_COMPLETED)
                # Validate every completed result before scheduling more work.
                for future in done:
                    costs.update(future.result())
                for _ in done:
                    submit_next()
        except BaseException:
            for future in pending:
                future.cancel()
            raise
    return costs


def materialized_view_ids(base_schema, source, observed, candidates, builds):
    """Identify complete view observations and check the base graph counts."""
    def vertex_counts(stats):
        return {row['type_name']: row['count'] for row in stats['vertex_type_statistics']}

    def edge_counts(stats):
        return {row['type_name']: {
            (pair['source_vertex'], pair['destination_vertex']): pair['count']
            for pair in row['vertex_type_pair_statistics']}
            for row in stats['edge_type_statistics']}

    source_edges, observed_edges = edge_counts(source), edge_counts(observed)
    vertex_names = {row['type_name'] for row in base_schema['schema']['vertex_types']}
    edge_names = {row['type_name'] for row in base_schema['schema'].get('edge_types', [])}
    source_nodes, observed_nodes = vertex_counts(source), vertex_counts(observed)
    if (any(name not in source_nodes or source_nodes[name] != observed_nodes.get(name)
            for name in vertex_names)
            or any(name not in source_edges or source_edges[name] != observed_edges.get(name)
                   for name in edge_names)):
        raise ValueError('Materialized statistics do not match the base graph cardinalities')

    properties = {(row['vertex_type'], row['property'])
                  for row in observed.get('property_statistics', {}).get('properties', [])
                  if row.get('complete') is True}
    result = set()
    for cid, candidate in candidates.items():
        branches = builds[cid]['branches']
        kind = candidate['storage']['kind']
        if kind == 'derived_edge' and branches and all(
                tuple(branch['labels']) in observed_edges.get(branch['target'], {})
                and not branch['value_columns'] and not branch.get('presence_column')
                for branch in branches):
            result.add(cid)
        if kind == 'vertex' and branches:
            columns = {(branch['target'], column) for branch in branches
                       for column in [*branch['value_columns'], branch.get('presence_column')] if column}
            if columns and columns <= properties:
                result.add(cid)
    return result


def pricing_batches(jobs, records, batch_size, materialized_views=None):
    """Use materialized statistics only for a complete physical view scope."""
    grouped = defaultdict(list)
    for job in jobs:
        views = None
        if materialized_views is not None:
            required = set() if job['id'].startswith('baseline:') else set(records[job['id']]['requires'])
            if required <= materialized_views:
                views = tuple(sorted(required))
        grouped[views].append(job)
    return [(views, scope[start:start + batch_size])
            for views, scope in grouped.items() for start in range(0, len(scope), batch_size)]


def estimate(args):
    """A metadata-only public entry point shared across workloads."""
    paths = {key: getattr(args, key).resolve() for key in
             ('enumeration', 'prepared', 'builds', 'schema', 'statistics', 'storage')}
    if getattr(args, 'resource_schema', None) is not None:
        paths['resource_schema'] = args.resource_schema.resolve()
    if getattr(args, 'materialized_statistics', None) is not None:
        if getattr(args, 'pricing_base_schema', None) is None:
            raise ValueError('Materialized statistics require the base schema without candidate views')
        paths['materialized_statistics'] = args.materialized_statistics.resolve()
        paths['pricing_base_schema'] = args.pricing_base_schema.resolve()
    import yaml
    if ('native_label_capacity' in yaml.safe_load(paths['schema'].read_text())
            and 'resource_schema' not in paths):
        raise ValueError('Native capacity metadata requires the physical source resource schema for pricing')
    root, engine = args.output.resolve(), args.engine.resolve()
    if root.exists() and any(root.iterdir()):
        raise ValueError('Use a fresh independent pricing directory')
    root.mkdir(parents=True, exist_ok=True)
    environment = {**os.environ, 'NEUG_DISABLE_INDEX_REWRITE': '1', 'NEUG_CARDINALITY_ESTIMATOR': 'selection'}
    environment.pop('NEUG_INDEX_REWRITE_ALLOW_TARGETS', None)
    if (engine.parent / 'libneug.so').is_file():
        os.environ['LD_LIBRARY_PATH'] = str(engine.parent)
        environment['LD_LIBRARY_PATH'] = str(engine.parent)
    guard = EngineGuard(engine)
    enumeration, prepared = read(paths['enumeration']), read(paths['prepared'])
    queries, jobs = complete_jobs(enumeration, prepared)
    builds = read(paths['builds'])
    fills = catalog_fills(builds)
    catalogs = {}
    materialized_views = None
    if 'materialized_statistics' in paths:
        from .check_automatic_rewrites import candidate_catalog

        if prepared.get('retained_online_version') or prepared.get('online_producer_jobs'):
            raise ValueError('Materialized statistics pricing requires a read-only workload')
        base_schema = yaml.safe_load(paths['pricing_base_schema'].read_text())
        candidates = {candidate['id']: candidate for candidate in enumeration['candidates']}
        materialized_views = materialized_view_ids(base_schema, read(paths['statistics']),
            read(paths['materialized_statistics']), candidates, builds)
        if not materialized_views:
            raise ValueError('Materialized statistics contain no complete observations for candidate views')
    batches = pricing_batches(jobs, prepared.get('job_records', {}), args.batch_size, materialized_views)
    if materialized_views is not None:
        for views in dict.fromkeys(views for views, _ in batches if views is not None):
            schema = base_schema
            for view in views:
                schema, _ = candidate_catalog(schema, candidates[view], builds[view])
            folder = root / 'catalogs' / digest(views)[:24]
            folder.mkdir(parents=True)
            schema_path = folder / 'schema.yaml'
            schema_path.write_text(yaml.safe_dump(schema, sort_keys=False))
            catalogs[views] = (schema_path, catalog_fills({view: builds[view] for view in views}))
    storage = read(paths['storage'])
    storage = storage.get('storage', storage)
    input_hashes = {str(path): file_hash(path) for path in paths.values()}
    manifest = dict(version=VERSION, input_sha256=input_hashes, engine_digest=guard.digest,
        generated_query_jobs=len(prepared['jobs']), baseline_jobs=sum(job['id'].startswith('baseline:') for job in jobs),
        original_online_update_jobs=len(prepared.get('online_producer_jobs', [])),
        explicit_complete_set_recipe_jobs=sum(bool(job.get('index_rewrite_recipe')) for job in jobs),
        pricing='explicit_generated_queries', implicit_rewrite_searches=0,
        catalog_source_metadata_only=True, executes_database_queries=False,
        query_timings_used=False, rewrite_costs_used=False,
        implementation_sha256={str(Path(__file__).resolve()): file_hash(__file__)})
    if materialized_views is not None:
        manifest['materialized_pricing'] = dict(
            statistics=str(paths['materialized_statistics']), view_ids=sorted(materialized_views),
            jobs=sum(len(chunk) for views, chunk in batches if views is not None),
            source_statistics_fallback='required_view_observations_incomplete')
    save(root / 'manifest.json', manifest)

    def batch(number, scoped_batch):
        views, chunk = scoped_batch
        folder = root / 'batches' / f'{number:04d}'
        if views is None:
            schema, statistics, definitions = paths['schema'], paths['statistics'], fills
        else:
            schema, definitions = catalogs[views]
            statistics = paths['materialized_statistics']
        request = dict(schema=str(schema), stats_path=str(statistics),
                       catalog_fills=definitions, queries=chunk, checkpoint_every=64,
                       include_statistics_output=False)
        save(folder / 'input.json', request)
        started = time.monotonic()
        with (folder / 'probe.log').open('w') as log:
            subprocess.run([str(engine), str(folder / 'input.json'), str(folder / 'result.json')],
                env=environment, stdout=log, stderr=subprocess.STDOUT, check=True, timeout=args.timeout)
        costs = batch_costs(chunk, read(folder / 'result.json'), fills=definitions)
        save(folder / 'costs.json', costs)
        save(folder / 'completed.json', dict(elapsed_seconds=time.monotonic() - started,
            request_sha256=digest(request), engine_digest=guard.digest,
            files_sha256={name: file_hash(folder / name) for name in ('input.json', 'result.json', 'costs.json')}))
        return costs

    started = time.monotonic()
    costs = price_batches(batches, batch, args.workers)
    guard.verify(full=True)
    if any(file_hash(path) != value for path, value in input_hashes.items()):
        raise ValueError('Pricing inputs changed during estimation')
    completed = completed_preparation(prepared, queries, costs)
    save(root / 'completed-preparation.json', completed)
    problem = priced_problem(enumeration, completed, storage, costs,
        provenance=dict(version=VERSION, manifest_sha256=file_hash(root / 'manifest.json'),
                        implicit_rewriter_used=False, uses_query_timings=False))
    if 'resource_schema' in paths:
        from .native_resources import apply_native_resources
        problem = apply_native_resources(problem, yaml.safe_load(paths['resource_schema'].read_text()),
                                         read(paths['builds']))
    problem['cost_model_version'] = 'execution-work-v2'
    problem['execution_policy'].update(selection_costs='generated_explicit_complete_query_plans',
        runtime_input='original_query_and_registered_index_set_only', implicit_rewrite_is_validation_only=True)
    if materialized_views is not None:
        problem['model_provenance']['materialized_pricing'] = manifest['materialized_pricing']
    save(root / 'costs.json', costs)
    save(root / 'problem.json', problem)
    result = dict(status='passed', priced_jobs=len(costs), elapsed_seconds=time.monotonic() - started,
                  implicit_rewrite_searches=0, query_executions=0, physical_builds=0)
    save(root / 'completed.json', result)
    print(json.dumps(result), flush=True)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('enumeration', 'prepared', 'builds', 'schema', 'statistics', 'storage', 'engine', 'output'):
        parser.add_argument('--' + name, type=Path, required=True)
    parser.add_argument('--resource-schema', type=Path,
                        help='Physical source schema with verified native label-frontier capacity')
    parser.add_argument('--materialized-statistics', type=Path,
                        help='Read-only statistics export of materialized views on the same graph')
    parser.add_argument('--pricing-base-schema', type=Path,
                        help='Base schema without candidate views for scoped materialized pricing')
    parser.add_argument('--workers', type=int, default=4)
    parser.add_argument('--batch-size', type=int, default=64)
    parser.add_argument('--timeout', type=float, default=600)
    args = parser.parse_args(argv)
    if min(args.workers, args.batch_size, args.timeout) <= 0:
        parser.error('Workers, batch size and timeout must be positive')
    estimate(args)


if __name__ == '__main__':
    main()
