"""Source adapters for the FinBench and LSQB indexed-query experiments."""
import copy
import csv
import re
from pathlib import Path

from myscripts.enumerate_bi_history import cypher_tokens, parameter_name
from myscripts.manual_index_catalog import statements
from .history import sha
from .select import digest

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_QUERIES = ROOT.parent / 'PathFold-experiment-docs/NeuG/queries'
WINDOW = {'start_time': '2021-07-23 06:10:16.747',
          'end_time': '2022-11-29 02:52:22.640'}
DEFAULT_PARAMETERS = {**WINDOW, 'threshold': 0.0, 'threshold1': 0.0,
                      'threshold2': 0.0, 'lowerbound': 0.0, 'upperbound': 1000000000.0}


def parameter_types(text):
    names = {parameter_name(token) for kind, token in cypher_tokens(text) if kind == 'parameter'}
    known = {**{n: 'INT64' for n in ('id', 'id1', 'id2')},
             **{n: 'TIMESTAMP' for n in WINDOW},
             **{n: 'DOUBLE' for n in DEFAULT_PARAMETERS if n not in WINDOW}}
    if names - known.keys():
        raise ValueError('Undeclared FinBench parameters: ' + str(sorted(names - known.keys())))
    return {name: known[name] for name in sorted(names)}


def source_inputs(dataset, queries_root=DEFAULT_QUERIES, *, include_q5=False,
                  automatic_only=False):
    if dataset not in ('finbench', 'lsqb'):
        raise ValueError('Expected finbench or lsqb')
    root = Path(queries_root).resolve()
    if automatic_only:
        if dataset != 'lsqb':
            raise ValueError('Automatic baseline discovery currently requires LSQB')
        paths = sorted((root / 'baseline' / dataset).glob('q*/query.cypher'))
        if not paths:
            raise ValueError('No original LSQB queries in ' + str(root / 'baseline' / dataset))
        queries, hashes, exclusions = [], {}, []
        for path in paths:
            qid = path.parent.name
            hashes[str(path)] = sha(path)
            if qid == 'q5' and not include_q5:
                exclusions.append({'query_id': qid, 'reason': 'Q5 requires --include-q5'})
                continue
            text = path.read_text().strip().rstrip(';')
            queries.append({'id': qid, 'template_id': qid, 'templates': [qid], 'names': [qid],
                            'role': 'workload', 'cypher': text,
                            'parameter_types': parameter_types(text), 'structural_parameters': []})
        return {'dataset': dataset, 'queries_root': str(root), 'queries': queries,
                'manual_builds': {}, 'source_files_sha256': hashes, 'exclusions': exclusions,
                'automatic_only': True,
                'query_discovery': 'all_original_baselines_independent_of_manual_index_files',
                'manual_policy': 'No manual reference is defined in automatic-only mode',
                'manual_parameter_scope': {}}
    paths = sorted((root / 'index' / dataset).glob('*/index.cypher'))
    if not paths:
        raise ValueError('No manual index files in ' + str(root / 'index' / dataset))
    queries, builds, hashes, exclusions = [], {}, {}, []
    for path in paths:
        qid = path.parent.name
        if dataset == 'finbench':
            filename = re.sub(r'^(tcr|tsr)(\d+)$', r'\1-\2.cypher', qid)
            baseline, optimized = (root / mode / dataset / filename for mode in ('baseline', 'optimized'))
        else:
            baseline = root / 'baseline' / dataset / qid / 'query.cypher'
            optimized = root / 'optimized' / dataset / qid / ('optimized.cypher' if qid == 'q7' else 'query.cypher')
        for source in (path, baseline, optimized):
            hashes[str(source)] = sha(source)
        if dataset == 'lsqb' and qid == 'q5' and not include_q5:
            exclusions.append({'query_id': qid, 'reason': 'Source index declares whole-pattern Q5 audit-only; use --include-q5 for a separately labelled run'})
            continue
        commands = statements(path.read_text())
        if any(kind == 'parameter' for command in commands for kind, _ in cypher_tokens(command)):
            raise ValueError('Manual build contains a runtime parameter: ' + str(path))
        # Identical Q1/Q3 and TSR4/TSR5 objects occupy storage only once.
        cid = 'manual-' + digest(commands)[:20]
        build = builds.setdefault(cid, {'commands': commands, 'files': [], 'owners': []})
        build['files'].append(str(path)); build['owners'].append(qid)
        text = baseline.read_text().strip().rstrip(';')
        queries.append({'id': qid, 'template_id': qid, 'templates': [qid], 'names': [qid],
                        'role': 'workload', 'cypher': text, 'parameter_types': parameter_types(text),
                        'structural_parameters': [], 'manual_cypher': optimized.read_text().strip().rstrip(';'),
                        'manual_requires': [cid]})
    return {'dataset': dataset, 'queries_root': str(root), 'queries': queries,
            'manual_builds': builds, 'source_files_sha256': hashes, 'exclusions': exclusions,
            'manual_policy': 'Fixed original index set with byte-identical setups deduplicated; not model OPT',
            'manual_parameter_scope': DEFAULT_PARAMETERS if dataset == 'finbench' else {}}


def sampling_query(query, count):
    """Sample graph matches, before any timing, using the declared fixed window.

    The structural prefix is taken from the original query. Identity predicates
    are removed only for this read-only sampler, never from workload templates.
    LIMIT follows DISTINCT so the sample has distinct identities.
    """
    text, qid = query['cypher'], query['id']
    if qid == 'tcr10':
        text = ("MATCH (person:Person)-[edge:PersonInvestCompany]->(:Company) "
                "WHERE $start_time < edge.timestamp AND edge.timestamp < $end_time "
                "RETURN DISTINCT person.id AS id LIMIT " + str(count + 1))
    elif qid == 'tsr2':
        text = ('MATCH (src:Account)-[edge:AccountTransferAccount]->(:Account) '
                'WHERE $start_time < edge.timestamp AND edge.timestamp < $end_time '
                'RETURN DISTINCT src.id AS id LIMIT ' + str(count))
    elif qid == 'tcr11':
        text = ('MATCH ()-[:PersonInvestCompany|CompanyInvestCompany]->(company:Company) '
                'RETURN DISTINCT company.id AS id LIMIT ' + str(count))
    else:
        # Keep both mandatory parts of TCR12, the complete TCR9 amount/ratio
        # restrictions, and TSR3's mandatory incoming-edge existence test.
        text = re.split(r'\bRETURN\b', text, maxsplit=1, flags=re.I)[0]
        if qid in ('tsr2', 'tsr3'):
            text = text.split('OPTIONAL MATCH')[0]
        aliases = {'tcr6': 'dstCard', 'tcr7': 'mid', 'tcr9': 'mid',
                   'tcr12': 'p1', 'tsr2': 'src', 'tsr3': 'dst', 'tsr4': 'src', 'tsr5': 'src'}
        # The baseline TCR6 spells the destination dst, not dstCard in some
        # source revisions. Resolve the identity owner from the actual text.
        owner = re.search(r'\((\w+)\s*:\s*\w+\s*\{\s*id\s*:\s*\$id\b', text)
        alias = owner.group(1) if owner else aliases[qid]
        text = re.sub(r'\bid\s*:\s*\$id\s*,\s*', '', text)
        text = re.sub(r',\s*id\s*:\s*\$id\b', '', text)
        text = re.sub(r'\{\s*id\s*:\s*\$id\s*\}', '', text)
        text += '\nRETURN DISTINCT ' + alias + '.id AS id LIMIT ' + str(count)
    types = parameter_types(text)
    return {'id': 'sample-' + qid, 'cypher': text, 'export_rows': True,
            'parameters': {name: DEFAULT_PARAMETERS[name] for name in types}, 'parameter_types': types}


def history_from_samples(inputs, samples, count):
    history = {}
    for query in inputs['queries']:
        qid = query['id']
        if not query['parameter_types']:
            history[qid] = [{'parameters': {}, 'count': 1}]
            continue
        ids = samples[qid]
        if not ids:
            raise ValueError('No matching identities for ' + qid)
        rows = []
        for i, identity in enumerate(ids[:count]):
            params = {**DEFAULT_PARAMETERS, 'id': identity, 'id1': identity,
                      'id2': ids[(i + 1) % len(ids)]}
            rows.append({'parameters': {name: params[name] for name in query['parameter_types']}, 'count': 1})
        history[qid] = rows
    return history


def archive_history(inputs, parameters, count):
    """Use original ordered complex-read rows; TSR files are absent in this archive.

    Return missing query IDs so callers can sample TSR identities from the same
    database and explicitly distinguish that provenance from archived parameters.
    """
    columns = {
        'tcr6': ['id', 'threshold1', 'threshold2', 'start_time', 'end_time', '_limit', '_order'],
        'tcr7': ['id', 'threshold', 'start_time', 'end_time', '_limit', '_order'],
        'tcr9': ['id', 'threshold', 'start_time', 'end_time', '_limit', '_order'],
        'tcr10': ['id1', 'id2', 'start_time', 'end_time'],
        'tcr11': ['id', 'start_time', 'end_time', '_limit', '_order'],
        'tcr12': ['id', 'start_time', 'end_time', '_limit', '_order'],
    }
    history, provenance, missing = {}, {}, []
    for query in inputs['queries']:
        qid = query['id']
        if not query['parameter_types']:
            history[qid] = [{'parameters': {}, 'count': 1}]
            continue
        number = re.search(r'\d+', qid).group()
        path = Path(parameters) / (('complex_' if qid.startswith('tcr') else 'simple_') + number + '_param.csv')
        if not path.exists():
            if qid.startswith('tcr'):
                raise FileNotFoundError(path)
            missing.append(qid)
            continue
        names = columns.get(qid, ['id', 'start_time', 'end_time'] if qid == 'tsr2' else
                            ['id', 'threshold', 'start_time', 'end_time'])
        rows = []
        with path.open(newline='') as stream:
            reader = csv.reader(stream, delimiter='|')
            next(reader)  # Original archive uses a single "..." header.
            for row in reader:
                if len(row) != len(names):
                    raise ValueError('Unexpected parameter width: ' + str(path))
                params = dict(DEFAULT_PARAMETERS)
                for name, value in zip(names, row):
                    if name.startswith('_'):
                        continue
                    params[name] = float(value) if name.startswith('threshold') else int(value)
                rows.append({'parameters': {name: params[name] for name in query['parameter_types']}, 'count': 1})
                if len(rows) == count:
                    break
        if not rows:
            raise ValueError('Empty parameter file: ' + str(path))
        history[qid] = rows
        provenance[qid] = {'file': str(path.resolve()), 'sha256': sha(path),
                           'selection': 'first rows in archive order, before timing', 'rows': len(rows)}
    return history, provenance, missing


def validate_manual_parameters(inputs, queries):
    """The shipped FinBench pool is valid only for its documented constants."""
    if inputs['dataset'] != 'finbench':
        return
    from datetime import datetime, timezone
    expected = {**DEFAULT_PARAMETERS, 'start_time': 1627020616747, 'end_time': 1669690342640}
    for query in queries:
        for execution in query['executions']:
            for name, value in execution['parameters'].items():
                if name not in expected:
                    continue
                if name in WINDOW and isinstance(value, str):
                    value = int(datetime.fromisoformat(value).replace(tzinfo=timezone.utc).timestamp() * 1000)
                if value != expected[name]:
                    raise ValueError('Manual fixed-window/threshold scope differs: ' + query['id'] + '/' + name)


def functional_contract_jobs(schema, statistics):
    """Request full-snapshot checks only where table counts permit an FD.

    Counts alone never establish uniqueness. These queries check all edges,
    not a sample or historical parameter instance.
    """
    from myscripts.rewrite_index_query import ident
    vertices = {row['type_name']: row['count'] for row in statistics['vertex_type_statistics']}
    jobs = []
    for edge in statistics['edge_type_statistics']:
        pairs = edge['vertex_type_pair_statistics']
        if len(pairs) != 1:
            continue
        pair = pairs[0]
        if pair['count'] > max(vertices[pair['source_vertex']], vertices[pair['destination_vertex']]):
            continue
        jobs.append({'id': 'functional:' + edge['type_name'], 'export_rows': True,
            'cypher': f"MATCH (s:{ident(pair['source_vertex'])})-[r:{ident(edge['type_name'])}]->"
                      f"(d:{ident(pair['destination_vertex'])}) RETURN count(*) AS edges, "
                      "count(DISTINCT s) AS sources, count(DISTINCT d) AS destinations",
            'expected_edges': pair['count'], 'relationship_type': edge['type_name']})
    return jobs


def functional_contracts(jobs, result):
    if not result.get('complete') or result.get('process_status', 0) != 0:
        raise ValueError('Functional contracts need completed full-snapshot validation')
    rows = {row['id']: row for row in result['queries']}
    constraints = []
    for job in jobs:
        row = rows.get(job['id'], {})
        values = row.get('rows', [])
        if (not row.get('ok') or len(values) != 1 or len(values[0]) != 3 or
                any(type(n) is not int or n < 0 for n in values[0]) or values[0][0] != job['expected_edges']):
            raise ValueError('Unproved functional relationship contract: ' + job['id'])
        count, sources, destinations = values[0]
        outgoing, incoming = count == sources, count == destinations
        if outgoing or incoming:
            constraints.append({'types': [job['relationship_type']], 'unique_endpoints': True,
                                'at_most_one_outgoing': outgoing, 'at_most_one_incoming': incoming})
    return constraints


def make_job(inputs, schema, schema_path, history, *, limits=None, relationship_constraints=None):
    if set(history) != {q['id'] for q in inputs['queries']}:
        raise ValueError('History must cover the exact included query set')
    labels = [v['type_name'] for v in schema['schema']['vertex_types']]
    scalar_types = ['INT64', 'DOUBLE', 'BOOL', 'STRING', 'TIMESTAMP', 'DATE']
    carrier = {'unique_key': True, 'covers_all_keys': True, 'preserves_null': True,
               'preserves_group_presence': True, 'resolves_destination_id': True,
               'source_labels': labels, 'scalar_types': scalar_types}
    queries = []
    for original in inputs['queries']:
        query = {k: copy.deepcopy(v) for k, v in original.items() if not k.startswith('manual_')}
        executions = []
        for i, row in enumerate(history[query['id']]):
            if set(row['parameters']) != set(query['parameter_types']):
                raise ValueError('History parameter names differ for ' + query['id'])
            n = row.get('count', 1)
            if isinstance(n, bool) or not isinstance(n, int) or n <= 0:
                raise ValueError('History count must be a positive integer')
            executions.append({'id': query['id'] + '-' + str(i), 'template': query['id'],
                               'parameters': row['parameters'], 'count': n})
        if not executions:
            raise ValueError('Empty history for ' + query['id'])
        query['executions'] = executions; queries.append(query)
    return {'schema': str(Path(schema_path).resolve()),
            'constraints': {'exact_arithmetic': False, **({'relationships': relationship_constraints}
                                                        if relationship_constraints is not None else {})},
            'limits': limits or {'path': 4 if inputs['dataset'] == 'lsqb' else 3, 'columns': 8, 'local': 128, 'views': 3,
                                 'max_generated': 32768 if inputs['dataset'] == 'lsqb' else 4096,
                                 'max_combinations': 262144 if inputs['dataset'] == 'lsqb' else 32768,
                                 'predicate_subsets': 64, 'complete': True, 'prefixes': True},
            'carriers': [{**carrier, 'name': inputs['dataset'] + ' vertex properties', 'kind': 'vertex'},
                         {**carrier, 'name': inputs['dataset'] + ' derived pairs', 'kind': 'derived_edge',
                          'destination_labels': labels, 'relationship_type': 'IDX_SUMMARY'}],
            'queries': queries, 'history_metadata': {'parameter_mode': 'shared',
                'candidate_generation_allowed': True,
                'execution_count': sum(e['count'] for q in queries for e in q['executions']),
                'frequency_semantics': 'normalized supplied counts; sampled identities, not observed QPS'},
            'benchmark_scope': {'dataset': inputs['dataset'], 'exclusions': inputs['exclusions'],
                'manual_queries_or_catalog_used_for_generation': False,
                'runtime_dependent_predicates_allowed_in_views': False,
                'source_relationship_uniqueness_assumed': False,
                'relationship_contract_scope': 'validated immutable database snapshot' if relationship_constraints else None}}
