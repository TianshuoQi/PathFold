#!/usr/bin/env python3
"""Measure the current NeuG BI, LSQB, FinBench TCR and Hetionet index set."""
from __future__ import annotations
import sys

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "experiments/_shared/scripts/benchmark"))
import re
import time
import yaml

import neug_experiment as exp
import run_exp6_neug as flow

WORKLOADS = ('bi', 'lsqb', 'finbench', 'hetionet')
EXPECTED_SETUPS = {'bi': 18, 'lsqb': 7, 'finbench': 7, 'hetionet': 23}


def plan(docs):
    """Load the frozen 55-setup schedule and check every executed source hash."""
    result = json.loads((docs/'experiments/exp-2/setup-plan.json').read_text())
    if set(result) != set(WORKLOADS):
        raise ValueError('Exp2 workload set differs from the formal schedule')
    for workload, tasks in result.items():
        if len(tasks) != EXPECTED_SETUPS[workload]:
            raise ValueError(f'{workload}: setup count differs from the formal schedule')
        for task in tasks:
            path = docs/task['path']
            if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != task['source_sha256']:
                raise ValueError(f'{workload}/{task["query"]}: frozen index source changed: {path}')
    return result


def source(docs, task):
    path = docs/task['path']
    return dict(path=task['path'], text=path.read_text(), sha256=exp.sha(path))


def timed_setup(side, src, task, output, params=None):
    event = dict(workload=side.workload, query=task['query'], source=src['path'],
                 parameter=1 if task['parameterized'] else '', threads=side.execution_threads)
    exp.common.emit(output/'execution.jsonl', dict(event, event='build-start'))
    started = time.perf_counter()
    previous_reset = os.environ.get('NEUG_BENCHMARK_FAST_NODE_FILL_RESET')
    if side.workload == 'bi' and task['query'] == 'BI5':
        os.environ['NEUG_BENCHMARK_FAST_NODE_FILL_RESET'] = 'fresh'
    try:
        side.setup(src, params or {})
    except BaseException as error:
        exp.common.emit(output/'execution.jsonl', dict(event, event='build-failed', error=repr(error)))
        raise
    finally:
        if previous_reset is None:
            os.environ.pop('NEUG_BENCHMARK_FAST_NODE_FILL_RESET', None)
        else:
            os.environ['NEUG_BENCHMARK_FAST_NODE_FILL_RESET'] = previous_reset
    seconds = time.perf_counter()-started
    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError('invalid build duration')
    row = dict(event, build_seconds=seconds, status='PASS',
               source_sha256=src['sha256'], shared_queries=','.join(task.get('shared_queries', [])))
    exp.common.emit(output/'construction.jsonl', row)
    exp.common.emit(output/'execution.jsonl', dict(row, event='build-finish'))
    print(f"{side.workload}/{task['query']}: {seconds:.3f}s", flush=True)
    return row


class GenericSide:
    def __init__(self, args, workload, database, output):
        flow.prepare_import_path(args)
        from neug.database import Database
        self.workload, self.output = workload, output
        self.execution_threads = args.threads
        self.db = Database(str(database), mode='w', max_thread_num=self.execution_threads, checkpoint_on_close=True)
        self.conn = self.db.connect()

    def rows(self, text):
        return list(self.conn.execute(text, num_threads=self.execution_threads))

    def catalog(self):
        return self.rows('CALL show_indexes() RETURN *')

    def setup(self, src, params):
        records = []
        for index, raw in enumerate(exp.statements(src['text']), 1):
            text = re.sub(r'//[^\n]*', '', re.sub(r'/\*.*?\*/', '', raw, flags=re.S)).strip()
            if not text:
                continue
            started = time.perf_counter()
            status = 'FAIL'
            try:
                self.rows(text)
                status = 'PASS'
            finally:
                seconds = time.perf_counter()-started
                records.append(dict(workload=self.workload, source=src['path'], statement_index=index,
                    statement_kind=text.split()[0].upper(), statement=text, seconds=seconds,
                    status=status, threads=self.execution_threads))
                if status != 'PASS':
                    for row in records:
                        exp.common.emit(self.output/'statements.jsonl', row)
        # Serial statement execution: record writing stays outside the setup timer.
        self.pending_records = records

    def close(self):
        self.conn.close()
        self.db.close()


def run(args, tasks):
    settings = exp.read(args.config)
    workload = args.workload
    required_paths = {
        'node_fill': (args.engine_src/'src/execution/execute/ops/batch/batch_insert_vertex.cc',
                      'NEUG_BENCHMARK_FAST_NODE_FILL_RESET'),
        'rel_fill': (args.engine_src/'src/execution/execute/ops/batch/batch_insert_edge.cc',
                     'std::adjacent_find(keys.begin(), keys.end())'),
        'rel_reset': (args.engine_src/'src/execution/execute/ops/batch/batch_insert_edge.cc',
                      'edge_label_id_,names,defaults,8'),
        'fresh_rel_fill': (args.engine_src/'src/storages/graph/graph_interface.cc',
                           'return BatchAddEdges(src_label, dst_label, edge_label, std::move(supplier));'),
        'internal_id_fill': (args.engine_src/'src/storages/graph/graph_interface.cc',
                             'graph_.BatchAddEdgesByInternalIds('),
        'vertex_pair_dedup': (args.engine_src/'src/execution/common/operators/retrieve/dedup.cc',
                              'std::dynamic_pointer_cast<IVertexColumn>'),
        'numeric_arrow_fill': (args.engine_src/'src/execution/execute/ops/batch/batch_update_utils.cc',
                               'builder.AppendValues(typed->data())'),
        'identity_reshuffle': (args.engine_src/'src/execution/execute/ops/batch/batch_insert_edge.cc',
                               'if (needs_filter)'),
    }
    required_paths['fresh_rel_entry'] = (
        args.engine_src/'src/execution/execute/ops/batch/batch_insert_edge.cc',
        'NEUG_BENCHMARK_FAST_FRESH_REL_FILL')
    for path, marker in required_paths.values():
        if marker not in path.read_text():
            raise ValueError(f'NeuG source lacks the Exp2 FILL optimization: {path}')
    if 'std::sort(sorted_keys.begin(), sorted_keys.end())' not in (
            args.engine_src/'src/execution/execute/ops/batch/batch_insert_vertex.cc').read_text():
        raise ValueError('NeuG source lacks integer-key FILL validation optimization')
    if workload == 'bi' and 'BatchUpdateEdgePropertyForFill' not in (
            args.engine_src/'src/execution/execute/ops/retrieve/direct_degree_aggregate.cc').read_text():
        raise ValueError('NeuG source lacks fused BI edge FILL batching')
    baseline = Path(settings['baselines'][workload]).resolve()
    output = args.output.resolve()
    if output.exists():
        raise ValueError(f'use a fresh output directory: {output}')
    if not (baseline/'graph.yaml').is_file() or (baseline/'neugdb.lock').exists():
        raise ValueError(f'missing or active source database: {baseline}')
    if workload == 'bi':
        schema = yaml.safe_load((baseline/'graph.yaml').read_text())['schema']
        for entry in schema['vertex_types']:
            if entry['type_name'].upper() not in ('COMMENT', 'POST'):
                continue
            names = {prop['property_name'] for prop in entry['properties']}
            if names & {'likeCount', 'replyCount'}:
                raise ValueError('BI5 fresh FILL requires absent likeCount/replyCount columns')
    database = output/'databases/optimized'
    exp.disjoint(baseline, database)
    output.mkdir(parents=True)
    sources = {task['path']: source(args.docs_root, task) for task in tasks}
    identity = flow.engine_identity(args)
    exp.write(output/'run.json', dict(experiment='Exp-2', workload=workload, threads=args.threads,
        samples=1, parameter_group=1, identity=identity, source_db=str(baseline),
        timing='complete DDL/reset/FILL setup; copy/open/inspection/checkpoint excluded',
        maintenance_registration=False,
        fresh_rel_bulk_fill=True,
        direct_node_fill_reset=True,
        integer_key_fill_validation=True,
        parallel_rel_fill_reset=True,
        fused_bi_edge_fill_batch=workload == 'bi',
        fresh_internal_id_edge_fill=True,
        vertex_pair_dedup=True,
        numeric_arrow_fill=True,
        identity_reshuffle_elision=True,
        fresh_bi5_fill=workload == 'bi',
        tasks=tasks, sources=sources))
    context = None
    if workload == 'bi':
        argv = ['--scale', 'sf10', '--stage', 'optimized', '--root-dir', str(output),
                '--engine-src', str(args.engine_src), '--build-dir', str(args.build_dir),
                '--source-db', str(baseline), '--threads', '1', '--setup-threads', str(args.threads),
                '--profile-index-costs', '--single-connection', '--skip-fill-maintainers']
        context = flow.build_context(flow.parse_args(argv))
        # Exp2 also measures frozen definitions outside the Exp1 view catalog.
        for task in tasks:
            context.roles[task['path']] = (int(task['query'][2:]), task['parameterized'])
        context.run = output
        (output/'optimized').mkdir()
        flow.session_environment(context, output/'optimized')
    else:
        (output/'logs').mkdir()
        os.environ['GLOG_log_dir'] = str(output/'logs')
    os.environ.update(NEUG_DISABLE_INDEX_REWRITE='1', NEUG_BENCHMARK_SKIP_FILL_MAINTAINERS='1',
                      NEUG_KEEP_EMPTY_FILL_INDEX='1', NEUG_PROFILE_FILL='1')
    os.environ['NEUG_BENCHMARK_FAST_FRESH_REL_FILL'] = '1'
    os.environ['NEUG_BENCHMARK_FAST_NODE_FILL_RESET'] = '1'
    # Source files remain closed: count/catalog inspection uses the independent copy.
    exp.common.module('index_build_copy', 'experiments/_shared/scripts/benchmark/run_exp1_part1.py').copy_database(baseline, database)
    side = (flow.NeuGSide(context, database, 'optimized', execution_threads=args.threads) if context else
            GenericSide(args, workload, database, output))
    side.workload = workload
    records = []
    try:
        if context:
            counts = [side.execute('MATCH(n) RETURN count(n)', {}, False)[1][0][0],
                      side.execute('MATCH()-[r]->() RETURN count(r)', {}, False)[1][0][0]]
        else:
            counts = [side.rows('MATCH(n) RETURN count(n)')[0][0],
                      side.rows('MATCH()-[r]->() RETURN count(r)')[0][0]]
        expected = exp.read(args.docs_root/'experiments/exp-2/manifest.json')['dataset_counts'][workload]
        catalog = side.catalog()
        if counts != expected or catalog:
            raise ValueError(f'input size/catalog mismatch: {counts}, expected {expected}; catalog={catalog}')
        exp.write(output/'input-check.json', dict(counts=counts, catalog=catalog))
        for task in tasks:
            params = None
            if task['parameterized']:
                row = next(r for r in context.rows if r['query']==task['query'].lower().replace('bi','bi-')
                           and int(r['sample_index'])==1)
                params = context.part.bindings(row, 'neug')
            records.append(timed_setup(side, sources[task['path']], task, output, params))
            if not context:
                for row in side.pending_records:
                    exp.common.emit(output/'statements.jsonl', row)
            exp.csvwrite(output/'construction.csv', records)
        exp.write(output/'catalog.json', side.catalog())
    finally:
        side.close()
    exp.write(output/'acceptance.json', dict(status='PASS', completed=len(records), expected=len(tasks),
        scope='all declared setups completed; graph counts and clean initial catalog verified'))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path)
    parser.add_argument('--workload', choices=WORKLOADS)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--engine-src', type=Path)
    parser.add_argument('--build-dir', type=Path)
    parser.add_argument('--docs-root', type=Path, default=flow.REPO)
    parser.add_argument('--threads', type=int, default=64, help='FILL and database worker threads')
    parser.add_argument('--plan', action='store_true')
    args = parser.parse_args()
    if args.threads < 1:
        parser.error('--threads must be positive')
    tasks = plan(args.docs_root)
    if args.plan:
        print(json.dumps(tasks, indent=2))
        return
    if any(getattr(args, k) is None for k in ('config', 'workload', 'output', 'engine_src', 'build_dir')):
        parser.error('--config, --workload, --output, --engine-src and --build-dir are required')
    args.python_deps = None
    run(args, tasks[args.workload])


if __name__ == '__main__':
    main()
