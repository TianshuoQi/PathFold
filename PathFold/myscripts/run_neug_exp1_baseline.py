"""NeuG protocol adapter: SF1 validation and separate formal SF10 measurement."""
import argparse
import csv
import datetime as dt
import gc
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from types import SimpleNamespace
from string import Template

SOURCE = Path(__file__).resolve().parents[1]


DEFAULT_QUERIES = (2, 3, 4, 5, 6, 8, 9, 10, 12, 13, 14, 15, 16, 17, 19, 20)


def select_queries(part, value):
    requested = tuple(sorted(set(map(int, value.split(','))))) if value else DEFAULT_QUERIES
    if not set(requested) <= set(DEFAULT_QUERIES) | {11}:
        raise ValueError('Unsupported query scope (BI11 is an optional correctness control)')
    part.EXCLUDED['neug'] = tuple(q for q in part.QUERIES if q not in requested)
    return part.selected('neug')


def module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    value = importlib.util.module_from_spec(spec)
    sys.modules[name] = value
    spec.loader.exec_module(value)
    return value


def disk(path):
    """Resolve a run path; with PATHFOLD_WORK_DIR set, it must lie beneath it."""
    path = path.resolve()
    root = os.environ.get('PATHFOLD_WORK_DIR')
    if root and not path.is_relative_to(Path(root).expanduser().resolve()):
        raise RuntimeError(f'Path must be under PATHFOLD_WORK_DIR={root}: {path}')
    return path


def dataset_directory(root, dataset):
    """SF1 protocol validation must never be routed into formal Exp1 output."""
    root = Path(root)
    if dataset == 'bi-sf1':
        return root / 'validation' / dataset / 'neug'
    if dataset == 'bi-sf10':
        return root / 'experiments/exp1/part1/neug' / dataset
    raise ValueError(f'Unsupported BI dataset: {dataset}')


def protocol_directory(docs):
    current = docs / 'experiments/_shared/scripts/benchmark'
    return current if (current / 'run_exp1_part1.py').is_file() else docs / 'scripts/benchmark'


def source_identity(docs):
    # git diff alone omits untracked migration sources. Enumerate only source
    # trees through git (no recursive filesystem walk through databases/caches).
    names = subprocess.check_output(
        ['git', 'ls-files', '-z', '--cached', '--others', '--exclude-standard', '--',
         'src', 'include', 'tests/rewrite', 'tests/execution', 'tools/python_bind', 'myscripts'],
        cwd=SOURCE).decode().split('\0')
    code_suffixes = {'.c', '.cc', '.cpp', '.cxx', '.h', '.hpp', '.hh', '.py', '.pyi',
                     '.cypher', '.cmake', '.proto', '.sh'}
    source_files = {}
    for name in sorted(set(names) - {''}):
        path = SOURCE / name
        if path.suffix not in code_suffixes and path.name != 'CMakeLists.txt':
            continue
        if path.is_symlink():
            source_files[name] = dict(symlink=os.readlink(path))
        elif path.is_file():
            source_files[name] = hashlib.sha256(path.read_bytes()).hexdigest()
        elif not path.exists():
            source_files[name] = None  # A tracked deletion is part of identity.
    paths = [SOURCE / 'myscripts' / name for name in
             ('run_neug_exp1_baseline.py', 'run_neug_exp1_optimized.py')]
    paths += [protocol_directory(docs) / name for name in ('run_exp1_part1.py', 'neug_experiment.py')]
    paths += [docs / 'NeuG/scripts/benchmark' / name for name in ('run_workload.py', 'render_bi_node_indexes.py')]
    return dict(commit=subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=SOURCE, text=True).strip(),
                diff_sha256=hashlib.sha256(subprocess.check_output(
                    ['git', 'diff', 'HEAD', '--', 'src', 'include', 'tools/python_bind'], cwd=SOURCE)).hexdigest(),
                source_files=source_files,
                adapters={str(path): hashlib.sha256(path.read_bytes()).hexdigest() for path in paths})


class NeuGEngine:
    system = 'neug'

    def __init__(self, database, side, templates, part, docs, build, read_only=False, allow_writes=False, dataset=None):
        from neug.database import Database
        self.side, self.templates, self.part = side, templates, part
        self.dataset = dataset
        self.split_statements = module('exp1_neug_split', protocol_directory(docs) / 'neug_experiment.py').statements
        self.h = module('exp1_neug_render', docs / 'NeuG/scripts/benchmark/run_workload.py')
        self.f = module('exp1_neug_nodes', docs / 'NeuG/scripts/benchmark/render_bi_node_indexes.py')
        self.db = Database(str(database), mode='r' if read_only or (side == 'baseline' and not allow_writes) else 'w',
                           max_thread_num=1, checkpoint_on_close=side == 'optimized' and not read_only)
        self.conn = self.db.connect()
        self.runtime = dict(database=str(database), query_threads=1, source_identity=source_identity(docs),
            library=str(build / 'src/libneug.so'), library_sha256=hashlib.sha256((build / 'src/libneug.so').read_bytes()).hexdigest(),
            source_commit=subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=SOURCE, text=True).strip())
        os.environ['NEUG_DISABLE_INDEX_REWRITE'] = '1' if side == 'baseline' else '0'

    def execute(self, text, params, timed=True):
        text = self.part.strip(text)
        q = next((q for q, path in self.templates.items() if self.part.strip(path.read_text()) == text), None)
        if q is not None:
            display = {k: v.date().isoformat() if isinstance(v, dt.datetime) else v for k, v in params.items()}
            if q in (2, 8, 16):
                text = self.f.render(f'bi{q}', display)['query']
            elif q == 15:
                # The source window and original query must bind the same
                # typed constants; no handwritten optimized query is used.
                literals = {k: self.f.sql_literal(v) for k, v in params.items()}
                for name in ('s', 't', 'arg0', 'arg1'):
                    literals[name] = '$' + name
                text = Template(text).substitute(literals)
            elif q == 19:
                for key in ('city2Id', 'city1Id'):
                    text = text.replace('{}', str(display[key]), 1)
            elif q != 12:
                path = self.templates[q]
                text = self.h.fill_bi_template(path.name, text, display)
        needed = set(re.findall(r'\$([A-Za-z_]\w*)', text))
        bindings = {k: v for k, v in params.items() if k in needed}
        before = time.perf_counter()
        if q == 15:
            rows = []
            for statement in self.split_statements(text):
                keys = set(re.findall(r'\$([A-Za-z_]\w*)', statement))
                rows = list(self.conn.execute(statement, parameters={k:v for k,v in bindings.items() if k in keys}))
        else:
            rows = list(self.conn.execute(text, parameters=bindings))
        elapsed = time.perf_counter() - before
        if q == 17 and getattr(self, 'dataset', None) == 'bi-sf1' and not rows:
            raise RuntimeError('SF1 BI17 validation parameter returned no rows; update the authoritative ten-case manifest before measurement')
        return elapsed, self.part.common.canonical(rows)

    def setup(self, source, params=None):
        raise RuntimeError('Index setup is forbidden in the baseline stage')

    def close(self):
        self.conn.close(); self.db._connections.clear(); self.conn = None
        gc.collect(); self.db.close(); self.db = None; gc.collect()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--root-dir', type=Path, required=True)
    parser.add_argument('--docs-root', type=Path, required=True)
    parser.add_argument('--build-dir', type=Path, required=True)
    parser.add_argument('--source-db', type=Path, required=True)
    parser.add_argument('--run-id', required=True)
    parser.add_argument('--dataset', choices=('bi-sf1', 'bi-sf10'), default='bi-sf1')
    parser.add_argument('--queries', default='', help='Comma-separated query numbers; default user-selected 16 BI queries')
    args = parser.parse_args()
    root, source_db = disk(args.root_dir), disk(args.source_db)
    build = disk(args.build_dir)
    dataset = disk(dataset_directory(root, args.dataset))
    run = disk(dataset / 'runs' / args.run_id)
    run.mkdir(parents=True, exist_ok=False)
    for name in ('tmp', 'cache', 'baseline', 'query-sources'):
        disk(run / name).mkdir()
    for key in ('TMPDIR', 'TMP', 'TEMP'):
        os.environ[key] = str(run / 'tmp')
    sys.dont_write_bytecode = True
    os.environ.update(PYTHONDONTWRITEBYTECODE='1', PYTHONPYCACHEPREFIX=str(run / 'cache'), XDG_CACHE_HOME=str(run / 'cache'),
                      GLOG_v='0', GLOG_log_dir=str(run / 'baseline'))
    os.environ.pop('DEBUG', None)
    log = (run / 'console.log').open('w', buffering=1)
    os.dup2(log.fileno(), 1); os.dup2(log.fileno(), 2)
    sys.path[:0] = [str(build / 'tools/python_bind'), str(SOURCE / 'tools/python_bind'), str(protocol_directory(args.docs_root))]
    part = module('neug_exp1_part1_protocol', protocol_directory(args.docs_root) / 'run_exp1_part1.py')
    queries = select_queries(part, args.queries)
    sample_count = len(queries) * 10 * 4
    part.STATIC['neug'] = ()
    part.execute_query = lambda engine, text, params, timed=True: engine.execute(text, params, timed=timed)
    selected = json.loads((args.docs_root / 'NeuG/queries/automatic-selected.json').read_text())['queries']
    templates = {int(q['query'][2:]): args.docs_root / 'NeuG/queries' / q['baseline']
                 for q in selected if q['workload'] == 'bi'}
    part.source_file = lambda system, kind, q: templates[q]
    files = {str(path.relative_to(part.REPO)): part.source(path) for path in templates.values()}
    for value in files.values():
        (run / 'query-sources' / (value['sha256'] + '.cypher')).write_text(value['text'])
    (run / 'queries.json').write_text(json.dumps(files, indent=2) + '\n')
    parameter_source = args.docs_root / 'parameters' / args.dataset / 'experiment-benchmark.csv'
    parameter_hash = hashlib.sha256(parameter_source.read_bytes()).hexdigest()
    rows = part.collect_parameters(args.dataset)
    assert hashlib.sha256(parameter_source.read_bytes()).hexdigest() == parameter_hash, 'Parameters changed while reading'
    for query in queries:
        cases = [row for row in rows if row['query'] == f'bi-{query}']
        if len(cases) != 10 or {int(row['sample_index']) for row in cases} != set(range(1, 11)):
            raise RuntimeError(f'BI{query}: expected fixed parameter indices 1..10')
    with (run / 'parameters.csv').open('w', newline='') as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]), delimiter='|'); writer.writeheader(); writer.writerows(rows)
    assert not (source_db / 'neugdb.lock').exists(), 'Source database must be offline'
    assert not any(p.is_symlink() for p in source_db.rglob('*'))
    copies = disk(run / 'databases')
    copies.mkdir()
    base, opt = disk(copies / 'baseline'), disk(copies / 'optimized')
    if base.exists() or opt.exists():
        raise RuntimeError('Fresh measurement requires unused run database paths; use a new --run-id')
    part.copy_database(source_db, base)
    part.copy_database(base, opt)
    protocol = SimpleNamespace(cases=10, warmups=1, repetitions=3, resume=False,
                               measure_queries=(), defer_queries=(), dataset=args.dataset)
    run_record = dict(system='neug', dataset=args.dataset, root_dir=str(root),
        purpose='protocol-validation' if args.dataset == 'bi-sf1' else 'formal-exp1',
        formal_comparison_eligible=args.dataset == 'bi-sf10',
        queries=part.selected('neug'), blocked_queries={},
        cases=10, warmups=1, repetitions=3, schedule='parameter-major-build-once',
        order=['all baseline', 'index setup', 'all optimized'],
        protocol_source=str(args.docs_root / 'experiments/exp-1/README.md'),
        measurement_loop=str(protocol_directory(args.docs_root) / 'run_exp1_part1.py'),
        parameter_source=str(args.docs_root / 'parameters' / args.dataset / 'experiment-benchmark.csv'),
        parameter_source_sha256=parameter_hash,
        variants=part.VARIANTS, baseline=str(base), optimized=str(opt), command=sys.argv)
    (run / 'run.json').write_text(json.dumps(run_record, indent=2) + '\n')
    emit = part.common.emit
    completed = 0
    def progress(path, record):
        nonlocal completed
        emit(path, record)
        if path.name == 'samples.jsonl':
            completed += 1
            with (run / 'progress.log').open('a') as handle:
                handle.write(f"baseline {record['query']} parameter={record['parameter']} {record['phase']} iteration={record['iteration']} seconds={record['seconds']:.6f}\n")
            (run / 'progress.json').write_text(json.dumps(dict(stage='baseline', completed=completed,
                expected=sample_count, optimized_started=False, latest={k:v for k,v in record.items() if k!='rows'}), default=str) + '\n')

    part.common.emit = progress
    engine = NeuGEngine(base, 'baseline', templates, part, args.docs_root, build, allow_writes=15 in queries, dataset=args.dataset)
    try:
        assert engine.execute('CALL SHOW_INDEXES() RETURN *', {}, timed=False)[1] == [], 'Baseline contains indexes'
        counts = [engine.execute(q, {}, timed=False)[1][0][0] for q in ('MATCH(n) RETURN count(n)', 'MATCH()-[r]->() RETURN count(r)')]
        assert counts == part.COUNTS[args.dataset], counts
        engine.runtime['dataset_counts'] = counts
        part.measure(engine, protocol, rows, files, run / 'baseline')
    finally:
        engine.close()
    assert hashlib.sha256(parameter_source.read_bytes()).hexdigest() == parameter_hash, 'Authoritative parameters changed during baseline'
    assert completed == sample_count, completed
    (run / 'baseline-complete.json').write_text(json.dumps(dict(completed=completed, expected=completed,
        optimized_started=False, baseline_indexes=0)) + '\n')
    print('BASELINE COMPLETE', completed, flush=True)


if __name__ == '__main__':
    main()
