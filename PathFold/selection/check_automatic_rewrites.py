"""Certify automatic index reads from original queries using compiler metadata.

Each raw candidate gets an isolated compiler catalog. Usage records schedule
original query owners only; their bindings, recipes and rewritten text never
reach production discovery. This module never executes DDL, FILL or queries.
"""

import argparse
import copy
import hashlib
import json
import os
from collections import Counter
from pathlib import Path
import re
import subprocess

import yaml

from myscripts.enumerate_bi_history import read_json, validate_candidate_parameter_independence
from myscripts.estimate_bi_index_costs import catalog_properties, yaml_type
from myscripts.index_native_materialization import native_realizations
from myscripts.index_rewrite_catalog_guard import ensure_catalog_isolation


DEFAULT_PROBE = Path(__file__).resolve().parents[1] / 'build/examples/cpp/check_index_rewrites'


def _write_json(path, value):
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + '\n')


def _type(name):
    return {'temporal': {'date': ''}} if name == 'DATE' else yaml_type(name)


def _property(carrier, name, kind, *, allow_existing=False):
    properties = carrier.setdefault('properties', [])
    existing = [p for p in properties if p['property_name'] == name]
    expected = _type(kind)
    if existing:
        if not allow_existing or len(existing) != 1 or existing[0]['property_type'] != expected:
            raise ValueError('Physical property namespace/type collision: ' + name)
        return
    properties.append(dict(property_id=max((p['property_id'] for p in properties), default=-1) + 1,
                           property_name=name, property_type=expected))


def declared_base_schema(enumeration, schema):
    """Declare producer output types without executing their online updates."""
    result = copy.deepcopy(schema)
    edges = {edge['type_name']: edge for edge in result['schema'].get('edge_types', [])}
    for projection in catalog_properties(enumeration):
        name = projection['relationship_type']
        if name not in edges:
            raise ValueError('Unknown declared producer carrier: ' + name)
        _property(edges[name], projection['property'], projection['type'], allow_existing=True)
    return result


def candidate_catalog(schema, candidate, build):
    """Translate declared native branches into YAML; never parse/run DDL text."""
    result = copy.deepcopy(schema)
    vertices = {v['type_name']: v for v in result['schema']['vertex_types']}
    edges = {e['type_name']: e for e in result['schema'].setdefault('edge_types', [])}
    kind = candidate['storage']['kind']
    if kind not in ('vertex', 'edge', 'derived_edge'):
        raise ValueError('Unsupported declared native carrier kind: ' + str(kind))
    definition = {'id': candidate['enumerated_candidate_id'], 'fills': [], 'properties': [], 'relations': []}
    branches = build['branches']
    if not branches:
        raise ValueError('Native candidate has no typed physical branch')
    nodes = {node['binding']: node for node in candidate['nodes']}
    domains = [set(nodes[key]['labels']) for key in candidate['keys']]
    seen = set()
    for branch in branches:
        target, labels = branch['target'], branch['labels']
        if (len(labels) != len(domains) or any(label not in domain for label, domain in zip(labels, domains))
                or any(label not in vertices for label in labels)):
            raise ValueError('Native branch endpoints differ from declared candidate keys')
        if target in seen:
            raise ValueError('Native typed branches share a physical target')
        seen.add(target)
        if len(branch['value_columns']) != len(candidate['columns']):
            raise ValueError('Native branch value layout differs from candidate columns')
        if kind == 'vertex':
            if len(labels) != 1 or target != labels[0] or target not in vertices:
                raise ValueError('Unknown or mismatched native vertex carrier')
            carrier = vertices[target]
        elif kind == 'edge':
            if target != candidate['storage']['relationship_type'] or target not in edges:
                raise ValueError('Unknown or mismatched native edge carrier')
            carrier = edges[target]
            pairs = carrier.get('vertex_type_pair_relations', [])
            if len(pairs) != 1 or (pairs[0]['source_vertex'], pairs[0]['destination_vertex']) != tuple(labels):
                raise ValueError('Native edge property carrier requires one matching typed endpoint pair')
        else:
            if len(labels) != 2 or target in edges or target in vertices:
                raise ValueError('Derived edge target collides or lacks two typed endpoints')
            carrier = dict(type_id=max((e['type_id'] for e in edges.values()), default=-1) + 1,
                           type_name=target, properties=[], vertex_type_pair_relations=[
                               dict(source_vertex=labels[0], destination_vertex=labels[1], relation='MANY_TO_MANY')])
            result['schema']['edge_types'].append(carrier)
            edges[target] = carrier
            definition['relations'].append(target)
        columns = [(name, column['type']) for name, column in zip(branch['value_columns'], candidate['columns'])]
        if branch.get('presence_column'):
            columns.append((branch['presence_column'], 'BOOL'))
        for name, typ in columns:
            _property(carrier, name, typ)
            if kind != 'derived_edge':
                definition['properties'].append(dict(table=target, property=name))
        definition['fills'].append(branch['fill'])
    if not definition['properties'] and not definition['relations']:
        raise ValueError('Candidate has no declared physical read target')
    return result, definition


def run_probe(probe, schema_path, input_path, output_path, *, timeout):
    """Only the explicit compile-only executable is invoked, never a runner."""
    command = [str(probe), '--compile-only', '--schema', str(schema_path),
               '--input', str(input_path), '--output', str(output_path)]
    with output_path.with_suffix('.log').open('w') as log:
        process = subprocess.run(command, stdout=log, stderr=subprocess.STDOUT, timeout=timeout)
    if not output_path.is_file():
        raise ValueError(f'Compile-only probe returned {process.returncode} without a result; inspect {output_path.with_suffix(".log")}')
    result = read_json(output_path)
    if process.returncode and result.get('failure_stage') != 'environment':
        raise ValueError(f'Compile-only probe returned {process.returncode}; inspect {output_path.with_suffix(".log")}')
    return result


def _physical_key(read):
    if (not isinstance(read, dict) or not isinstance(read.get('table'), str) or not read['table'] or
            read.get('kind') not in ('property', 'relationship') or
            (read['kind'] == 'property' and (not isinstance(read.get('property'), str) or not read['property']))):
        raise ValueError('Probe physical-read evidence is missing typed table/property identity')
    return read.get('table'), read.get('kind'), read.get('property')


def _planned_index_read(row, registration):
    """A prepared plan can prove an owned read before later contract checks."""
    owned = {_physical_key(read) for read in registration.get('physical_reads', [])}
    introduced = {_physical_key(read) for read in row.get('introduced_reads', [])}
    return (registration.get('registered') is True and row.get('planned') is True and
            bool(owned & introduced))


def _same_output_contract(row):
    columns = row.get('columns')
    return (isinstance(columns, list) and bool(columns) and all(
                isinstance(column, dict) and isinstance(column.get('name'), str) and
                isinstance(column.get('type'), str) and column['type'] for column in columns) and
            columns == row.get('baseline_columns'))


def _verified_witness(row, registration, identifier):
    """Do not turn a successful prepare or a covered flag into certification."""
    return (_planned_index_read(row, registration) and _same_output_contract(row) and
            row.get('automatic_rewrite_success') is True and
            row.get('output_contract_preserved') is True and
            identifier in row.get('candidate_ids', []))


def _complete_request(query):
    return (query.get('role') != 'computation_source' and
            not query.get('computation_source_query_ids') and not query.get('depends_on'))


def audit(enumeration, schema, output, *, probe=DEFAULT_PROBE, max_candidates=None,
          timeout=60, probe_runner=run_probe, provenance=None):
    """Retain the raw denominator and all failures; a miss is catalog-local."""
    if max_candidates is not None and (type(max_candidates) is not int or max_candidates < 0):
        raise ValueError('max_candidates must be a nonnegative integer or None')
    if timeout <= 0:
        raise ValueError('timeout must be positive')
    raw = enumeration['candidates']
    ids = [candidate['id'] for candidate in raw]
    if any(not isinstance(cid, str) or not cid for cid in ids) or len(set(ids)) != len(ids):
        raise ValueError('Raw candidate IDs must be nonempty and unique')
    queries = {query['id']: query for query in enumeration['input']['queries']}
    if len(queries) != len(enumeration['input']['queries']):
        raise ValueError('Original query IDs must be unique')
    owners = {cid: set() for cid in ids}
    for use in enumeration.get('uses', []):
        owner = use.get('source', '').rsplit('/', 2)[0]
        for cid in use.get('candidate_ids', []):
            if cid in owners:
                owners[cid].add(owner)
    output = Path(output).resolve()
    output.mkdir(parents=True, exist_ok=False)
    probe = Path(probe).resolve()
    base = declared_base_schema(enumeration, schema)
    primary = {}
    for vertex in base['schema']['vertex_types']:
        keys = vertex.get('primary_keys', [])
        if len(keys) == 1:
            properties = [p for p in vertex.get('properties', []) if p['property_name'] == keys[0]]
            if len(properties) == 1 and (properties[0]['property_type'].get('primitive_type') == 'DT_SIGNED_INT64'
                                         or 'string' in properties[0]['property_type']):
                primary[vertex['type_name']] = keys[0]
    records = []
    attempted_limit = len(raw) if max_candidates is None else max_candidates
    for index, original in enumerate(raw):
        cid = original['id']
        record = dict(id=cid, kind=original.get('kind'), storage_kind=original.get('storage', {}).get('kind'),
                      related_query_ids=sorted(owners[cid]), status='not_attempted',
                      automatic_witness=False, complete_request_witness=False, witness_queries=[], query_results=[],
                      planned_index_read=False, planned_index_read_with_output_contract=False,
                      complete_request_planned_index_read_with_output_contract=False,
                      planned_read_queries=[], planned_read_with_output_contract_queries=[])
        records.append(record)
        if index >= attempted_limit:
            record['reason'] = 'Explicit max_candidates limit'
            continue
        folder = output / f'candidate-{index:06d}'
        folder.mkdir()
        record['artifacts'] = str(folder)
        try:
            isolated = dict(enumeration, candidates=[original], uses=[])
            validate_candidate_parameter_independence(isolated)
            native, _, builds, rejected = native_realizations(isolated, primary)
            candidate = native['candidates'][0]
            native_id = candidate['id']
            record['native_id'] = native_id
            record['native_storage_kind'] = candidate['storage']['kind']
            record['physical_source_query'] = candidate['source_query']
            record['physical_definition_key'] = candidate.get('physical_definition_key', candidate['definition_key'])
            if candidate.get('native_physical_realization'):
                record['native_physical_realization'] = copy.deepcopy(candidate['native_physical_realization'])
            if native_id in rejected or native_id not in builds:
                raise ValueError(rejected.get(native_id, 'Native conversion produced no build'))
        except (KeyError, IndexError, TypeError, ValueError) as error:
            record.update(status='native_conversion_failed', reason=str(error))
            continue
        try:
            physical_schema, definition = candidate_catalog(base, candidate, builds[native_id])
        except (KeyError, IndexError, TypeError, ValueError) as error:
            record.update(status='metadata_declaration_failed', reason=str(error))
            continue
        originals = []
        for owner in sorted(owners[cid]):
            if owner not in queries:
                record['query_results'].append(dict(id=owner, automatic_rewrite_success=False,
                                                     failure_stage='unknown_original_query'))
                continue
            query = queries[owner]
            try:
                ensure_catalog_isolation(query['cypher'])
            except ValueError as error:
                record['query_results'].append(dict(id=owner, automatic_rewrite_success=False,
                    failure_stage='catalog_isolation', error=str(error)))
                continue
            originals.append({key: copy.deepcopy(query[key]) for key in ('id', 'cypher', 'parameter_types') if key in query})
        schema_path, input_path, result_path = folder / 'schema.yaml', folder / 'input.json', folder / 'result.json'
        schema_path.write_text(yaml.safe_dump(physical_schema, sort_keys=False))
        _write_json(input_path, dict(candidates=[definition], queries=originals))
        if not owners[cid]:
            record.update(status='no_related_original_query', reason='No Usage owner schedules an original query')
            continue
        try:
            result = probe_runner(probe, schema_path, input_path, result_path, timeout=timeout)
            if (result.get('compile_only') is not True or result.get('executes_queries') is not False or
                    result.get('executes_fills') is not False or result.get('opens_database') is not False or
                    result.get('contract_source') != 'GResultSchema_alias_contract' or
                    result.get('discovery_input') != 'original_query_and_registered_fill_catalog'):
                raise ValueError('Probe output lacks compile-only production discovery and output-contract evidence')
            registrations = result.get('candidates', [])
            if len(registrations) != 1 or registrations[0].get('id') != cid:
                raise ValueError('Probe output does not identify the isolated raw candidate')
            registration = registrations[0]
            record['registration'] = registration
            expected_queries = {query['id'] for query in originals}
            reported_queries = [row.get('id') for row in result.get('queries', [])]
            if result.get('failure_stage') != 'environment' and (len(reported_queries) != len(expected_queries) or
                                                                 set(reported_queries) != expected_queries):
                raise ValueError('Probe output differs from scheduled original queries')
            for row in result.get('queries', []):
                detail = dict(row, witness_scope='complete_request' if _complete_request(queries[row['id']]) else 'component_only')
                planned_read = _planned_index_read(row, registration)
                planned_with_output = planned_read and _same_output_contract(row)
                detail['planned_index_read'] = planned_read
                detail['planned_index_read_with_output_contract'] = planned_with_output
                if planned_read:
                    record['planned_index_read'] = True
                    record['planned_read_queries'].append(row['id'])
                if planned_with_output:
                    record['planned_index_read_with_output_contract'] = True
                    record['planned_read_with_output_contract_queries'].append(row['id'])
                    record['complete_request_planned_index_read_with_output_contract'] |= _complete_request(queries[row['id']])
                verified = _verified_witness(row, registration, cid)
                detail['verified_automatic_witness'] = verified
                record['query_results'].append(detail)
                if verified:
                    record['witness_queries'].append(row['id'])
                    record['automatic_witness'] = True
                    record['complete_request_witness'] |= _complete_request(queries[row['id']])
            if registration.get('registered') is not True:
                record.update(status='environment_blocked' if result.get('failure_stage') == 'environment' else 'registration_failed',
                              reason=registration.get('error', result.get('error', 'Production FILL registration failed')))
            elif record['complete_request_witness']:
                record['status'] = 'complete_request_rewrite_witness'
            elif record['automatic_witness']:
                record['status'] = 'component_rewrite_witness'
            else:
                record.update(status='no_witness_in_isolated_catalog',
                    reason='No supplied original query produced a contract-preserving new physical read in this isolated catalog; companion-index plans were not searched')
        except (OSError, subprocess.SubprocessError, KeyError, TypeError, ValueError) as error:
            record.update(status='probe_failed', reason=str(error), automatic_witness=False,
                          complete_request_witness=False, witness_queries=[], planned_index_read=False,
                          planned_index_read_with_output_contract=False,
                          complete_request_planned_index_read_with_output_contract=False,
                          planned_read_queries=[], planned_read_with_output_contract_queries=[])
    not_attempted = [row['id'] for row in records if row['status'] == 'not_attempted']
    witnessed = [row['id'] for row in records if row['automatic_witness']]
    complete = [row['id'] for row in records if row['complete_request_witness']]
    report = dict(format_version=1, compile_only=True, executes_queries=False, executes_fills=False,
        executes_ddl=False, opens_database=False, raw_candidate_count=len(raw), attempted_candidate_count=len(raw) - len(not_attempted),
        automatic_witness_count=len(witnessed), complete_request_witness_count=len(complete),
        planned_index_read_count=sum(row['planned_index_read'] for row in records),
        planned_index_read_with_output_contract_count=sum(row['planned_index_read_with_output_contract'] for row in records),
        complete_request_planned_index_read_with_output_contract_count=sum(
            row['complete_request_planned_index_read_with_output_contract'] for row in records),
        all_candidates_have_automatic_witness=bool(raw) and len(witnessed) == len(raw),
        all_candidates_have_complete_request_witness=bool(raw) and len(complete) == len(raw),
        attempted_all_raw_candidates=not not_attempted, not_attempted_candidate_ids=not_attempted,
        raw_candidate_ids=ids, status_counts=dict(Counter(row['status'] for row in records)),
        catalog_scope='one_raw_candidate_with_all_its_native_branches_per_probe',
        discovery_input='original_query_and_registered_fill_catalog',
        scheduling_input='Usage owner identities only; no Usage bindings or rewritten query text',
        missed_candidates_are='unwitnessed_in_this_catalog_and_scheduled_query_scope_not_proven_unsupported',
        validates_execution_equivalence=False, validates_materialization_or_maintenance=False,
        provenance=provenance or {}, candidates=records)
    _write_json(output / 'report.json', report)
    return report


def check(enumeration_path, schema_path, output, **options):
    enumeration_path, schema_path = Path(enumeration_path).resolve(), Path(schema_path).resolve()
    enumeration = read_json(enumeration_path, share_references=True)
    schema_bytes = schema_path.read_bytes()
    declared_hash = enumeration.get('input', {}).get('schema_sha256')
    actual_hash = hashlib.sha256(schema_bytes).hexdigest()
    if declared_hash and declared_hash != actual_hash:
        raise ValueError('Schema content differs from candidate enumeration provenance')
    probe = Path(options.get('probe', DEFAULT_PROBE)).resolve()
    provenance = dict(enumeration=str(enumeration_path), schema=str(schema_path), probe=str(probe),
        enumeration_sha256=hashlib.sha256(enumeration_path.read_bytes()).hexdigest(), schema_sha256=actual_hash,
        probe_sha256=hashlib.sha256(probe.read_bytes()).hexdigest() if probe.is_file() else None)
    # Native representation changes are part of the candidate-to-catalog
    # contract. Record them as well as the compiled discovery implementation.
    root = Path(__file__).resolve().parents[1]
    provenance['adapter_sha256'] = {
        str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in [Path(__file__).resolve(), *sorted((root / 'myscripts').glob('index_native_*.py')),
                     root / 'myscripts/export_index_fill_document.py', root / 'myscripts/rewrite_index_query.py']
    }
    # Discovery lives in libneug, so hashing just the small CLI binary cannot
    # identify the implementation used by this audit. Resolve the actual
    # loader choice, including an explicitly pinned LD_LIBRARY_PATH snapshot.
    provenance['library_sha256'] = {}
    provenance['library_paths'] = {}
    provenance['LD_LIBRARY_PATH'] = os.environ.get('LD_LIBRARY_PATH', '')
    if probe.is_file():
        try:
            linked = subprocess.run(['ldd', str(probe)], capture_output=True, text=True, timeout=10, check=True)
            for line in linked.stdout.splitlines():
                match = re.match(r'\s*(lib(?:neug|mimalloc)\.so[^\s]*)\s+=>\s+(\S+)', line)
                if match and Path(match[2]).is_file():
                    library = Path(match[2]).resolve()
                    provenance['library_paths'][match[1]] = str(library)
                    provenance['library_sha256'][match[1]] = hashlib.sha256(library.read_bytes()).hexdigest()
        except (OSError, subprocess.SubprocessError) as error:
            provenance['library_resolution_error'] = str(error)
    return audit(enumeration, yaml.safe_load(schema_bytes), output, provenance=provenance, **options)


def require_automatic_witnesses(report):
    """Generation readiness uses the production witness, never rendered SQL.

    Keep the original candidate denominator intact. This gate deliberately
    fails the generation instead of silently dropping unproved candidates.
    """
    candidates = report.get('candidates', [])
    identifiers = [candidate.get('id') for candidate in candidates]
    if (report.get('compile_only') is not True or report.get('opens_database') is not False or
            report.get('executes_queries') is not False or report.get('executes_fills') is not False or
            report.get('discovery_input') != 'original_query_and_registered_fill_catalog' or
            report.get('attempted_all_raw_candidates') is not True or
            report.get('raw_candidate_count') != len(candidates) or
            report.get('raw_candidate_ids') != identifiers or len(set(identifiers)) != len(identifiers)):
        raise ValueError('Automatic rewrite readiness requires a complete production metadata report')
    missing = [candidate['id'] for candidate in candidates
               if candidate.get('automatic_witness') is not True or not any(
                   query.get('verified_automatic_witness') is True and
                   _verified_witness(query, candidate.get('registration', {}), candidate['id'])
                   for query in candidate.get('query_results', []))]
    if missing:
        raise ValueError('Automatic rewrite generation is not ready: ' + str(len(missing)) + '/' +
                         str(len(candidates)) + ' original candidates have no implicit rewrite witness: ' +
                         ', '.join(missing))
    return dict(status='automatic_rewrite_ready', raw_candidate_count=len(candidates),
                automatic_witness_count=len(candidates),
                complete_request_witness_count=sum(c.get('complete_request_witness') is True for c in candidates),
                discovery_input=report['discovery_input'], executes_queries=False,
                scope='at_least_one_original_query_or_declared_component_per_candidate',
                validates_execution_equivalence=False)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--enumeration', required=True)
    parser.add_argument('--schema', required=True)
    parser.add_argument('--output', required=True, help='New output directory; existing reports are never overwritten')
    parser.add_argument('--probe', default=str(DEFAULT_PROBE))
    parser.add_argument('--max-candidates', type=int)
    parser.add_argument('--timeout', type=float, default=60)
    parser.add_argument('--require-all', action='store_true',
                        help='Fail unless every original candidate has a production implicit rewrite witness')
    args = parser.parse_args(argv)
    report = check(args.enumeration, args.schema, args.output, probe=args.probe,
                   max_candidates=args.max_candidates, timeout=args.timeout)
    print(json.dumps({key: report[key] for key in ('raw_candidate_count', 'attempted_candidate_count',
        'planned_index_read_count', 'planned_index_read_with_output_contract_count',
        'complete_request_planned_index_read_with_output_contract_count',
        'automatic_witness_count', 'complete_request_witness_count', 'status_counts', 'not_attempted_candidate_ids')}, ensure_ascii=False))
    if args.require_all:
        require_automatic_witnesses(report)


if __name__ == '__main__':
    main()
