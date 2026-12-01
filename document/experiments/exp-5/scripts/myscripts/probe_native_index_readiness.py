"""Execute exact native FILLs on separate empty copies of a physical schema.

This is an execution capability audit, not a benchmark or a semantic oracle.
It never opens the source database, changes candidate definitions, or prices
views. A failed/partial audit cannot silently become an eligibility decision.
"""
from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import re
import resource
import shutil
import signal
import subprocess
import time

import yaml

from .index_native_storage_model import maintenance_layout

VERSION = 'actual_empty_native_ready_v1'
MEMORY_LIMIT = 2 * 1024**3
PRIVATE_PREFIX = '__neug_fill_state_'


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def save(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False) + '\n')
    temporary.replace(path)


def ids(value, name):
    if not isinstance(value, list) or any(not isinstance(x, str) or not x for x in value) or len(value) != len(set(value)):
        raise ValueError(name + ' must be a list of unique nonempty strings')
    return value


def candidate_jobs(native, builds, requested):
    """Validate the full supplied pool; preserve command bytes and dependency order."""
    rows = native['candidates']
    names = ids([row['id'] for row in rows], 'Native candidate IDs')
    if set(names) != set(builds):
        raise ValueError('Native enumeration and builds must contain exactly the same IDs')
    by_id = {row['id']: row for row in rows}
    for cid in names:
        dependencies = ids(by_id[cid].get('requires', []), 'Candidate requires')
        if set(dependencies) - set(names):
            raise ValueError('Unknown native dependency: ' + cid)
        build = builds[cid]
        if not build.get('branches'):
            raise ValueError('Candidate has no native branches: ' + cid)
        # Typed branches can share an existing carrier and its ALTER TABLE.
        # Match the renderer's ordered DDL deduplication while retaining every
        # branch FILL, including repeated FILL bytes.
        flattened, seen_ddl = [], set()
        for branch in build['branches']:
            for command in branch['ddl']:
                if command not in seen_ddl:
                    flattened.append(command)
                    seen_ddl.add(command)
            flattened.append(branch['fill'])
        if build.get('commands') != flattened or any(not isinstance(c, str) or not c.strip() for c in flattened):
            raise ValueError('Exact branch commands differ from native build: ' + cid)
    jobs = []
    for cid in ids(requested, 'Requested candidate IDs'):
        if cid not in by_id:
            raise ValueError('Unknown requested candidate: ' + cid)
        active, done, closure = set(), set(), []

        def visit(name):
            if name in active:
                raise ValueError('Native dependency cycle: ' + name)
            if name in done:
                return
            active.add(name)
            for dependency in by_id[name].get('requires', []):
                visit(dependency)
            active.remove(name)
            done.add(name)
            closure.append(name)

        visit(cid)
        jobs.append(dict(id=cid, closure=closure, candidate_sha256=digest(by_id[cid]),
            build_sha256=digest(builds[cid]),
            commands=[command for name in closure for command in builds[name]['commands']],
            branches=[dict(branch, owner=name) for name in closure for branch in builds[name]['branches']]))
    return jobs


def verify_source_schema(schema, proof):
    """Only copy metadata from an attested index-free common, never its graph."""
    schema = Path(schema)
    if (proof.get('status') != 'passed' or proof.get('fills_executed') != 0 or
            type(proof.get('fills_executed')) is not int or
            proof.get('business_queries_executed') != 0 or
            type(proof.get('business_queries_executed')) is not int):
        raise ValueError('Source schema requires an index-free, business-query-free common proof')
    rows = [row for row in proof.get('final_database_snapshot', []) if row[0] == 'schema']
    stat = schema.stat()
    if rows != [['schema', stat.st_size, stat.st_mtime_ns]]:
        raise ValueError('Binary schema differs from common completion snapshot')
    capacity = proof.get('native_label_capacity', {})
    if (type(capacity.get('edge_label_frontier')) is not int or
            not 0 <= capacity['edge_label_frontier'] <= 255 or
            capacity.get('maximum_edge_label_frontier') != 255 or capacity.get('label_bits') != 8):
        raise ValueError('Missing actual physical label capacity')
    return capacity


def expected_capacity(job, source_schema, source_capacity):
    existing = {table['type_name'] for table in source_schema['schema']['edge_types']}
    created = {branch['target'] for branch in job['branches'] if any(
        re.match(r'\s*CREATE\s+REL\s+TABLE\b', command, re.I) for command in branch['ddl'])}
    frontier = source_capacity['edge_label_frontier'] + len(created - existing)
    if frontier > 255:
        raise ValueError('Candidate dependency closure exceeds physical label capacity')
    return frontier


def create_empty_database(path, schema_bytes, schema_sha256, context):
    path = Path(path)
    if hashlib.sha256(schema_bytes).hexdigest() != schema_sha256:
        raise ValueError('Copied binary schema bytes differ from pinned input')
    path.mkdir()  # Never reuse, open, or erase a pre-existing database.
    (path / 'checkpoint').mkdir()
    (path / 'schema').write_bytes(schema_bytes)
    save(path / '.index-runtime-sandbox', dict(owner=VERSION, context=context,
        source_schema_sha256=schema_sha256, source_data_files_copied=0))


def ready_inventory(raw, branches, *, prepared):
    if (raw.get('complete') is not True or raw.get('prepare_only') is not prepared or
            raw.get('executes_queries') is not (not prepared) or len(raw.get('queries', [])) != 1):
        raise ValueError('Incomplete or incorrectly scoped native READY output')
    row = raw['queries'][0]
    if (row.get('id') != 'ready-inventory' or row.get('ok') is not True or
            row.get('plan_capture_ok') is not True or row.get('plan_source') != 'opened_database_catalog'):
        raise ValueError('Missing actual opened-catalog READY inventory')
    samples = row.get('samples', [])
    if prepared:
        if samples != []:
            raise ValueError('Read-only preparation unexpectedly executed a sample')
    elif (len(samples) != 1 or samples[0].get('ok') is not True or samples[0].get('row_count') != 1):
        raise ValueError('The diagnostic RETURN 1 did not complete exactly once')
    inventory = row.get('ready_fill_indexes', [])
    if (len(inventory) != len(branches) or
            len({entry.get('name') for entry in inventory}) != len(inventory)):
        raise ValueError('Actual READY inventory differs from the complete dependency closure')
    owned, used = [], set()
    for entry in inventory:
        actual = entry.get('target_columns', [])
        if (not isinstance(entry.get('name'), str) or not entry['name'] or entry.get('state') != 'READY' or
                not isinstance(actual, list) or any(not isinstance(x, str) for x in actual) or
                len(actual) != len(set(actual))):
            raise ValueError('Malformed native READY entry')
        choices = []
        for index, branch in enumerate(branches):
            public = list(branch['value_columns']) + ([branch['presence_column']] if branch.get('presence_column') else [])
            if (entry['table'] == branch['target'] and set(public) <= set(actual) and
                    all(x in public or x.startswith(PRIVATE_PREFIX) for x in actual)):
                choices.append((index, public))
        if len(choices) != 1 or choices[0][0] in used:
            raise ValueError('READY branch ownership is missing, duplicated, or ambiguous')
        index, public = choices[0]
        used.add(index)
        owned.append(dict(entry, owner=branches[index]['owner'], branch_index=index,
                          private_columns=[x for x in actual if x not in public]))
    return sorted(owned, key=lambda entry: entry['name'])


def private_layout(owned, branches, native_by_id, schema):
    """Compare hidden state types, never measured allocations or row counts."""
    aliases = {'DT_SIGNED_INT64': 'INT64', 'DT_SIGNED_INT32': 'INT32',
               'DT_DOUBLE': 'DOUBLE', 'DT_FLOAT': 'FLOAT', 'DT_BOOL': 'BOOL'}
    result = []
    for entry in owned:
        branch = branches[entry['branch_index']]
        kind = 'vertex_types' if len(branch['labels']) == 1 else 'edge_types'
        tables = [table for table in schema['schema'][kind] if table['type_name'] == entry['table']]
        if len(tables) != 1:
            raise ValueError('Physical target schema is missing or ambiguous')
        properties = {prop['property_name']: prop['property_type'] for prop in tables[0].get('properties', [])}
        actual = []
        for name in entry['private_columns']:
            spec = properties.get(name, {})
            if spec.get('primitive_type') not in aliases:
                raise ValueError('Missing or unsupported physical private-state type: ' + name)
            actual.append(aliases[spec['primitive_type']])
        expected = maintenance_layout(native_by_id[entry['owner']])
        if Counter(actual) != Counter(column['type'] for column in expected['internal_columns']):
            raise ValueError('Actual private state differs from independent native layout: ' + entry['owner'])
        result.append(dict(owner=entry['owner'], entry=entry['name'], private_columns=entry['private_columns'],
                           private_types=actual, independent_layout=expected))
    return result


def process_classification(returncode, timed_out, stderr):
    if timed_out:
        return 'inconclusive_timeout'
    if returncode is not None and returncode < 0:
        return 'inconclusive_signal'
    if any(text in stderr for text in ('std::bad_alloc', 'Cannot allocate memory', 'out of memory')):
        return 'inconclusive_resource_failure'
    if returncode == 0:
        return 'process_passed'
    if 'Cannot register READY FILL index' in stderr and 'no compatible maintenance strategy' in stderr:
        return 'rejected_actual_maintainer_strategy'
    return 'inconclusive_execution_failure'


def summarize(requested, rows):
    if [row['id'] for row in rows] != requested:
        raise ValueError('The actual preflight did not cover every requested ID exactly once')
    statuses = Counter(row['status'] for row in rows)
    return dict(version=VERSION, complete=True,
        status='passed' if set(statuses) <= {'accepted_empty_native_ready'} else 'not_passed',
        requested_candidate_ids=requested, counts=dict(statuses), candidates=rows,
        scope='actual_empty_FILL_and_reopened_READY_only',
        opens_database=True, executes_fills=True, business_queries_executed=0,
        uses_prices_for_eligibility=False, runtime_feedback_used_for_prices=False,
        candidate_exclusion_applied=False, nonempty_maintenance_semantics_validated=False)


def _limits():
    resource.setrlimit(resource.RLIMIT_AS, (MEMORY_LIMIT, MEMORY_LIMIT))
    resource.setrlimit(resource.RLIMIT_CPU, (45, 45))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))


def run_process(runner, environment, folder, job, timeout):
    folder.mkdir()
    save(folder / 'input.json', job)
    started = time.monotonic()
    timed_out = False
    with (folder / 'stdout.log').open('w') as stdout, (folder / 'stderr.log').open('w') as stderr:
        process = subprocess.Popen([str(runner), str(folder / 'input.json'), str(folder / 'output.json')],
            env=environment, stdout=stdout, stderr=stderr, start_new_session=True, preexec_fn=_limits)
        save(folder / 'running.json', dict(pid=process.pid, process_group=process.pid,
            input_sha256=sha(folder / 'input.json'), started_utc=time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())))
        try:
            code = process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            os.killpg(process.pid, signal.SIGKILL)
            code = process.wait()
        except BaseException:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
            raise
    status = process_classification(code, timed_out, (folder / 'stderr.log').read_text(errors='replace'))
    result = dict(status=status, returncode=code, timed_out=timed_out,
        elapsed_seconds=time.monotonic() - started, address_space_limit_bytes=MEMORY_LIMIT,
        cpu_limit_seconds=45, database_threads=1,
        artifact_sha256={str(p): sha(p) for p in folder.iterdir() if p.is_file()})
    save(folder / 'attempt.json', result)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('native-enumeration', 'native-builds', 'schema-binary', 'schema-proof', 'runner', 'library', 'output'):
        parser.add_argument('--' + name, type=Path, required=True)
    subset = parser.add_mutually_exclusive_group(required=True)
    subset.add_argument('--candidate', action='append')
    subset.add_argument('--all', action='store_true')
    parser.add_argument('--engine-evidence', type=Path)
    parser.add_argument('--source-controls', action='store_true')
    parser.add_argument('--keep-successful-databases', action='store_true')
    parser.add_argument('--timeout', type=float, default=60)
    args = parser.parse_args(argv)
    if not 0 < args.timeout <= 60:
        parser.error('Timeout must be positive and at most 60 seconds')
    # Check the supplied path before resolving symlinks, including dangling
    # links. An existing path is never an empty destination for this audit.
    if args.output.exists() or args.output.is_symlink():
        raise ValueError('Output must be fresh and outside the source database')
    for name in ('native_enumeration', 'native_builds', 'schema_binary', 'schema_proof', 'runner', 'library', 'output'):
        setattr(args, name, getattr(args, name).resolve())
    if args.output.exists() or args.schema_binary.parent in args.output.parents:
        raise ValueError('Output must be fresh and outside the source database')
    native = json.loads(args.native_enumeration.read_text())
    builds = json.loads(args.native_builds.read_text())
    requested = sorted(builds) if args.all else args.candidate
    jobs = candidate_jobs(native, builds, requested)
    by_id = {row['id']: row for row in native['candidates']}
    capacity = verify_source_schema(args.schema_binary, json.loads(args.schema_proof.read_text()))
    schema_yaml = args.schema_binary.with_name('graph.yaml')
    schema_stat = schema_yaml.stat()
    proof = json.loads(args.schema_proof.read_text())
    if [row for row in proof['final_database_snapshot'] if row[0] == 'graph.yaml'] != [
            ['graph.yaml', schema_stat.st_size, schema_stat.st_mtime_ns]]:
        raise ValueError('Physical YAML schema differs from common completion snapshot')
    source_schema = yaml.safe_load(schema_yaml.read_text())
    for job in jobs:
        job['expected_edge_label_frontier'] = expected_capacity(job, source_schema, capacity)
    paths = [args.native_enumeration, args.native_builds, args.schema_binary, args.schema_proof,
             schema_yaml, args.runner, args.library, Path(__file__).resolve(), Path(maintenance_layout.__code__.co_filename).resolve()]
    if args.engine_evidence:
        paths.append(args.engine_evidence.resolve())
    pinned = {str(path): sha(path) for path in paths}
    stats = {str(path): (path.stat().st_size, path.stat().st_mtime_ns, path.stat().st_ino) for path in paths}

    def unchanged(full=False):
        for filename, expected in stats.items():
            path = Path(filename)
            if ((path.stat().st_size, path.stat().st_mtime_ns, path.stat().st_ino) != expected or
                    full and sha(path) != pinned[filename]):
                raise ValueError('Pinned preflight input changed: ' + filename)

    environment = dict(os.environ, LD_LIBRARY_PATH=str(args.library.parent),
        OMP_NUM_THREADS='1', OPENBLAS_NUM_THREADS='1', NEUG_DISABLE_INDEX_REWRITE='0',
        TMPDIR=str(args.output))
    environment.pop('NEUG_INDEX_REWRITE_ALLOW_TARGETS', None)
    loaded = subprocess.run(['ldd', str(args.runner)], env=environment, capture_output=True, text=True, check=True).stdout
    matches = [Path(match.group(1)).resolve() for line in loaded.splitlines()
               if 'libneug.so' in line for match in [re.search(r'(?:=>\s+)?(/[^\s]+)\s+\(', line)] if match]
    if matches != [args.library]:
        raise ValueError('Runner does not resolve the explicitly pinned library')
    schema_bytes = args.schema_binary.read_bytes()
    args.output.mkdir(parents=True)
    (args.output / 'ldd.txt').write_text(loaded)
    context = dict(version=VERSION, input_sha256=pinned, candidate_ids=requested,
        source_capacity=capacity, schema_only_copy=True, database_threads=1,
        address_space_limit_bytes=MEMORY_LIMIT, timeout_seconds=args.timeout,
        source_controls=args.source_controls, automatic_retries=False)
    save(args.output / 'plan.json', context)
    context_id = digest(context)
    results = []
    for job in jobs:
        unchanged()
        folder = args.output / ('candidate-' + hashlib.sha256(job['id'].encode()).hexdigest()[:20])
        folder.mkdir()
        save(folder / 'definition.json', job)
        row = dict(id=job['id'], closure=job['closure'], candidate_sha256=job['candidate_sha256'],
                   build_sha256=job['build_sha256'], directory=str(folder))
        try:
            if args.source_controls:
                control = folder / 'source-database'
                create_empty_database(control, schema_bytes, pinned[str(args.schema_binary)], context_id)
                control_job = dict(database=str(control), commands=[command for name in job['closure'][:-1]
                    for command in builds[name]['commands']], queries=[dict(id='exact-source',
                    cypher=by_id[job['id']]['source_query'])], warmup=0, runs=1, max_rows=1000)
                attempt = run_process(args.runner, environment, folder / 'source-control', control_job, args.timeout)
                row['source_control'] = attempt
                if attempt['status'] != 'process_passed':
                    raise ValueError('Independent empty source control did not complete')
                raw = json.loads((folder / 'source-control/output.json').read_text())
                if raw.get('complete') is not True or len(raw.get('queries', [])) != 1 or raw['queries'][0].get('ok') is not True:
                    raise ValueError('Independent empty source control failed')
            database = folder / 'database'
            create_empty_database(database, schema_bytes, pinned[str(args.schema_binary)], context_id)
            query = dict(id='ready-inventory', cypher='RETURN 1', capture_logical_plan=True)
            build_job = dict(database=str(database), commands=job['commands'], queries=[query],
                             warmup=0, runs=1, max_rows=1)
            attempt = run_process(args.runner, environment, folder / 'build', build_job, args.timeout)
            row['build_attempt'] = attempt
            if attempt['status'] != 'process_passed':
                row['status'] = attempt['status']
            else:
                raw = json.loads((folder / 'build/output.json').read_text())
                inventory = ready_inventory(raw, job['branches'], prepared=False)
                actual_schema = yaml.safe_load((database / 'graph.yaml').read_text())
                save(folder / 'physical-schema.json', actual_schema)
                row['private_layout'] = private_layout(inventory, job['branches'], by_id, actual_schema)
                if raw.get('native_label_capacity', {}).get('edge_label_frontier') != job['expected_edge_label_frontier']:
                    raise ValueError('Actual native relation-label resources differ from exact commands')
                reopen_job = dict(database=str(database), commands=[], queries=[query], prepare_only=True,
                                  warmup=0, runs=1, max_rows=1)
                attempt = run_process(args.runner, environment, folder / 'reopen', reopen_job, args.timeout)
                row['reopen_attempt'] = attempt
                if attempt['status'] != 'process_passed':
                    row['status'] = attempt['status']
                else:
                    reopened = json.loads((folder / 'reopen/output.json').read_text())
                    if ready_inventory(reopened, job['branches'], prepared=True) != inventory:
                        raise ValueError('Restored READY inventory differs from actual construction')
                    row.update(status='accepted_empty_native_ready', ready_inventory=inventory,
                               native_label_capacity=raw['native_label_capacity'])
        except (ValueError, KeyError, OSError, TypeError) as error:
            row.update(status='inconclusive_evidence_or_layout_failure', error=str(error))
        unchanged()
        row['artifact_sha256'] = {str(path): sha(path) for path in folder.rglob('*')
            if path.is_file() and 'database' not in path.relative_to(folder).parts and
            'source-database' not in path.relative_to(folder).parts}
        save(folder / 'result.json', row)
        results.append(row)
        save(args.output / 'progress.json', dict(complete=False, candidates=results,
             requested_candidate_ids=requested, input_sha256=pinned))
        print(json.dumps(dict(id=row['id'], status=row['status']), sort_keys=True), flush=True)
        if row['status'] == 'accepted_empty_native_ready' and not args.keep_successful_databases:
            for name in ('database', 'source-database'):
                database = folder / name
                if database.exists():
                    owner = json.loads((database / '.index-runtime-sandbox').read_text())
                    if owner.get('context') != context_id or database.is_symlink():
                        raise ValueError('Refusing to remove a non-owned fixture')
                    shutil.rmtree(database)
    unchanged(full=True)
    result = summarize(requested, results)
    result.update(input_sha256=pinned, plan_sha256=sha(args.output / 'plan.json'),
                  schema_source_unchanged=True, source_data_files_copied=0)
    save(args.output / 'completed.json', result)
    return 0 if result['status'] == 'passed' else 1


if __name__ == '__main__':
    raise SystemExit(main())
