#!/usr/bin/env python3
"""NeuG BI measurement core for Exp1 Part1 and Exp6.

Load query and index definitions from the BI registry, prepare an independent
optimized database, and measure parameter groups with explicit thread budgets.
Baseline and optimized stages have separate result scopes. The optimized-only
entry uses one connection for count checks, index construction and measurement.
"""
from __future__ import annotations
import argparse
import csv
import datetime as dt
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from string import Template
from types import SimpleNamespace

REPO = Path(__file__).resolve().parents[4]
SCALES = ('sf1', 'sf3', 'sf10', 'sf30')
ALL_QUERIES = tuple(q for q in range(1, 21) if q not in (1, 7, 18))
VARIANTS = {2: '2a', 8: '8a', 10: '10a', 14: '14a', 15: '15a', 16: '16a', 19: '19a', 20: '20a'}
EXPECTED_STATIC_OWNERS = (2, 3, 4, 5, 6, 8, 9, 10, 11, 13, 14, 16, 17, 19, 20)
EXPECTED_PARAMETER_OWNERS = (2, 8, 13, 15, 16)
GRAPH_LABELS = {'node': ('PERSON', 'POST', 'COMMENT', 'FORUM'), 'relationship': ('KNOWS', 'HASCREATOR', 'REPLYOF')}
BI15_WINDOW_PROPERTY = 'windowInteractionSum'
BI15_MARKER = 'Successfully applied online window aggregate index:'
BI15_BINDS = ('person1Id', 'person2Id', 'startDate', 'endDate')
FILL_TARGET = re.compile(r'^FILL\s+([A-Za-z_]\w*(?:\([^)]*\))?)', re.IGNORECASE)
SCHEMA_TARGET = re.compile(r'^(?:ALTER|CREATE|DROP)\s', re.IGNORECASE)


def module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    value = importlib.util.module_from_spec(spec)
    sys.modules[name] = value
    spec.loader.exec_module(value)
    return value


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, default=str) + '\n')


def expected_counts(dataset):
    """Node and edge totals recorded by the accepted NeuG import."""
    # Totals are recorded in the checked-in Exp6 dataset contract.
    known = {'bi-sf1': [2997352, 17196776], 'bi-sf3': [8513157, 51035227],
             'bi-sf10': [27231349, 170343945], 'bi-sf30': [78244709, 505722361]}
    if dataset in known:
        return known[dataset]
    raise ValueError('unsupported NeuG BI dataset: ' + dataset)


def registry(docs):
    entries = {}
    for item in json.loads((docs / 'NeuG/queries/automatic-selected.json').read_text())['queries']:
        if item['workload'] != 'bi':
            continue
        number = int(item['query'][2:])
        entries[number] = {'baseline': docs / 'NeuG' / 'queries' / item['baseline'],
                           'optimized': docs / 'NeuG' / 'queries' / item['optimized'],
                           'static': [docs / 'NeuG' / 'queries' / p for p in item['index']],
                           'parameter': [docs / 'NeuG' / 'queries' / p for p in item['parameter_index']]}
    if tuple(sorted(entries)) != ALL_QUERIES:
        raise ValueError('BI registry must cover exactly %s, got %s' % (list(ALL_QUERIES), sorted(entries)))
    for number, entry in entries.items():
        for path in [entry['baseline'], entry['optimized'], *entry['static'], *entry['parameter']]:
            if not path.is_file():
                raise ValueError('BI%d references a missing file: %s' % (number, path))
    return entries


def index_plan(entries):
    """A shared static file is built once and owned by the first query that needs it.

    A query owns every static file of its registry entry that no earlier query declared,
    in the registry's order (e.g. BI4 owns forum-country and message-count, and BI3 owns
    the ROOT_POST file BI4, BI9, BI10 and BI12 share). Only the listed files are built.
    """
    static, parameter, seen = {}, {}, set()
    for number in sorted(entries):
        for path in entries[number]['static']:
            if str(path) in seen:
                continue
            seen.add(str(path))
            static.setdefault(number, []).append(path)
        if entries[number]['parameter']:
            if len(entries[number]['parameter']) != 1:
                raise ValueError('BI%d must declare exactly one parameter index' % number)
            parameter[number] = entries[number]['parameter'][0]
    if tuple(static) != EXPECTED_STATIC_OWNERS or tuple(parameter) != EXPECTED_PARAMETER_OWNERS:
        raise ValueError('index plan drifted from the validated schedule: static=%s parameter=%s'
                         % (list(static), list(parameter)))
    uncovered = [number for number in ALL_QUERIES
                 if number not in static and number not in parameter and not entries[number]['static']]
    if uncovered:
        raise ValueError('queries without any optimized setup: %s' % uncovered)
    return static, parameter


def index_statements(path, split, strip):
    """Classify one index file as schema (once), reset (per group) and FILL (per group)."""
    result = []
    for raw in split(path.read_text()):
        text = strip(raw)
        if not text:
            continue
        match = FILL_TARGET.match(text)
        kind = ('fill' if match else 'schema' if SCHEMA_TARGET.match(text) else 'reset')
        result.append({'kind': kind, 'target': match.group(1).lower() if match else None,
                       'normalized': ' '.join(text.split())})
    return result


def index_collection(docs, static, parameter, split, strip):
    """Collect the complete index set before opening any database.

    Static builds run once per batch. Parameter builds set their schema once and rebuild the
    FILL for each parameter group, so a target owned by an earlier static file is never rebuilt.
    """
    owners, files, skipped = {}, [], []
    for number, path in sorted((number, path) for number, paths in static.items() for path in paths):
        statements = []
        for item in index_statements(path, split, strip):
            key = item['target'] or 'text:' + item['normalized']
            statement = {'kind': item['kind'], 'target': item['target'], 'build': 'once-before-timing',
                         'sha256': hashlib.sha256(item['normalized'].encode()).hexdigest()[:16]}
            first = owners.get(key)
            if first is not None:
                if item['kind'] == 'fill' and first['normalized'] != item['normalized']:
                    raise ValueError('BI%d and BI%d claim FILL target %s with different definitions'
                                     % (first['number'], number, item['target']))
                statement['built_by'] = first['number']
                skipped.append({'query': number, 'kind': item['kind'], 'target': item['target'],
                                'built_by': first['number']})
            else:
                owners[key] = {'number': number, 'normalized': item['normalized']}
            statements.append(statement)
        files.append({'query': number, 'phase': 'static-build', 'path': str(path.relative_to(docs)),
                      'statements': statements})
    rebuilt = []
    for number, path in sorted(parameter.items()):
        statements = []
        for item in index_statements(path, split, strip):
            statements.append({'kind': item['kind'], 'target': item['target'],
                               'build': 'once-before-timing' if item['kind'] == 'schema' else 'once-per-parameter',
                               'sha256': hashlib.sha256(item['normalized'].encode()).hexdigest()[:16]})
            if item['kind'] == 'fill':
                first = owners.get(item['target'])
                if first is not None:
                    raise ValueError('BI%d rebuilds FILL target %s, which BI%d already builds statically'
                                     % (number, item['target'], first['number']))
                owners[item['target']] = {'number': number, 'normalized': item['normalized']}
        rebuilt.append({'query': number, 'phase': 'parameter-build', 'path': str(path.relative_to(docs)),
                        'statements': statements})
    return {'static_build_once': files, 'parameter_rebuilt_per_group': rebuilt,
            'shared_statement_skips': skipped}


def parameter_rows(docs, dataset, queries):
    path = docs / 'parameters' / dataset / 'experiment-benchmark.csv'
    if not path.is_file():
        raise RuntimeError('missing authoritative parameter manifest: %s' % path)
    with path.open(newline='') as handle:
        rows = list(csv.DictReader(handle, delimiter='|'))
    result = []
    for number in queries:
        name = 'bi-' + VARIANTS.get(number, str(number))
        matches = [dict(row, query='bi-%d' % number) for row in rows if row['query'] == name]
        if len(matches) != 10 or {int(row['sample_index']) for row in matches} != set(range(1, 11)):
            raise ValueError('%s/%s: expected ten unique parameter indices 1..10' % (path, name))
        result.extend(sorted(matches, key=lambda row: int(row['sample_index'])))
    return result, path


def protobuf_expectation(engine_src):
    text = (engine_src / 'tools/python_bind/neug/__init__.py').read_text()
    match = re.search(r'_EXPECTED_PROTOBUF_VERSION = os\.environ\.get\([^\n]*?"([\d.]+)"', text)
    if not match:
        raise RuntimeError('cannot read the NeuG protobuf expectation from %s' % engine_src)
    return match.group(1)


def prepare_import_path(args):
    if args.python_deps:
        from packaging.version import Version
        expected = protobuf_expectation(args.engine_src)
        location = args.python_deps / 'google' / 'protobuf' / '__init__.py'
        if not location.is_file():
            raise RuntimeError('--python-deps has no google.protobuf package: %s' % args.python_deps)
        version = re.search(r"^__version__ = ['\"]([^'\"]+)", location.read_text(), re.M)
        if not version or Version(version.group(1)) != Version(expected):
            raise RuntimeError('--python-deps provides protobuf %s but NeuG bundles %s'
                               % (version and version.group(1), expected))
        sys.path.insert(0, str(args.python_deps))
    sys.path[:0] = [str(args.build_dir / 'tools/python_bind'), str(args.engine_src / 'tools/python_bind'),
                    str(args.docs_root / 'experiments/_shared/scripts/benchmark')]
    for directory in (args.build_dir / 'src', args.build_dir / 'lib', args.build_dir / 'third_party/protobuf/lib',
                      args.build_dir / 'third_party/arrow/lib', args.build_dir / 'third_party/libgrape-lite/lib'):
        if directory.is_dir():
            os.environ['LD_LIBRARY_PATH'] = str(directory) + os.pathsep + os.environ.get('LD_LIBRARY_PATH', '')


def engine_identity(args):
    library = args.build_dir / 'src' / 'libneug.so'
    cache = (args.build_dir / 'CMakeCache.txt').read_text()
    match = re.search(r'^CMAKE_BUILD_TYPE:STRING=(.*)$', cache, re.M)
    build_type = match.group(1) if match else 'unknown'
    if build_type != 'Release':
        raise RuntimeError('NeuG experiments require a Release build, got ' + build_type)
    return {'build_type': build_type, 'library': str(library), 'library_sha256': hashlib.sha256(library.read_bytes()).hexdigest(),
            'runner': str(Path(__file__)), 'runner_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            'protocol_sha256': hashlib.sha256((args.docs_root / 'experiments/_shared/scripts/benchmark/run_exp1_part1.py').read_bytes()).hexdigest(),
            'renderer_sha256': hashlib.sha256((args.docs_root / 'NeuG/scripts/benchmark/render_bi_node_indexes.py').read_bytes()).hexdigest(),
            'docs_commit': subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=args.docs_root, text=True).strip(),
            'engine_src': str(args.engine_src),
            'engine_commit': subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=args.engine_src, text=True).strip(),
            'engine_dirty_diff_sha256': hashlib.sha256(subprocess.check_output(
                ['git', 'diff', 'HEAD', '--', 'src', 'include', 'tools/python_bind'], cwd=args.engine_src)).hexdigest()}


def window_index(row):
    return str(row[0]).upper() == 'KNOWS' and BI15_WINDOW_PROPERTY in {
        value.strip().strip('"\'') for value in str(row[3]).strip('[]').split(',')}


def retained_catalog(rows):
    return sorted([list(row) for row in rows if not window_index(row)], key=repr)


class PerCallThreadConnection:
    """One native connection, with a per-statement execution thread limit."""
    def __init__(self, connection, threads):
        self.connection, self.threads = connection, threads

    def execute(self, text, *args, **kwargs):
        kwargs.setdefault('num_threads', self.threads)
        return self.connection.execute(text, *args, **kwargs)

    def close(self):
        self.connection.close()


class SetupTimingConnection:
    """Record fully consumed setup calls, with native FILL detail in the driver log."""
    def __init__(self, connection, side, event):
        self.connection, self.side, self.event = connection, side, event
        self.sequence = 0

    def execute(self, text, *args, **kwargs):
        self.sequence += 1
        label = f"BI{self.event['query_number']}-build{self.event['build_call']}-statement{self.sequence}"
        os.environ['NEUG_FILL_PROFILE_LABEL'] = label
        started = time.perf_counter()
        status = 'FAIL'
        try:
            rows = list(self.connection.execute(text, *args, **kwargs))
            status = 'PASS'
            return rows
        finally:
            elapsed = time.perf_counter() - started
            kind = text.lstrip().split(None, 1)[0].upper()
            self.side.common.emit(self.side.context.run / 'optimized' / 'index-build-statements.jsonl',
                dict(self.event, label=label, statement_kind=kind, statement=text,
                     statement_sha256=hashlib.sha256(text.encode()).hexdigest(),
                     seconds=elapsed, setup_threads=self.side.execution_threads, status=status,
                     native_profile='NEUG_FILL_PROFILE in driver.log' if kind == 'FILL' else None))


class NeuGSide:
    """One side of a paired measurement, opened on an isolated database copy."""

    system = 'neug'

    def __init__(self, context, database, side, execution_threads=None):
        args = context.args
        prepare_import_path(args)
        from neug.database import Database
        self.args, self.context, self.side = args, context, side
        self.entries, self.static, self.parameter = context.entries, context.static, context.parameter
        self.files, self.roles = context.files, context.roles
        self.split = module('exp6_neug_split', args.docs_root / 'experiments/_shared/scripts/benchmark/neug_experiment.py').statements
        self.render_workload = module('exp6_neug_render', args.docs_root / 'NeuG/scripts/benchmark/run_workload.py')
        self.node_indexes = module('exp6_neug_nodes', args.docs_root / 'NeuG/scripts/benchmark/render_bi_node_indexes.py')
        self.part, self.common = context.part, context.part.common
        if (database / 'neugdb.lock').exists():
            raise RuntimeError('the database must be offline before it is opened: %s' % database)
        selected_threads = args.threads if execution_threads is None else execution_threads
        single = getattr(args, 'single_connection', False) and side == 'optimized'
        database_threads = max(args.threads, args.setup_threads) if single else selected_threads
        self.db = Database(str(database), mode='r' if side == 'baseline' else 'w',
                           max_thread_num=database_threads, checkpoint_on_close=side == 'optimized')
        self.conn = self.db.connect()
        if single:
            self.conn = PerCallThreadConnection(self.conn, selected_threads)
        self.templates = {number: self.part.strip(self.files[str(self.entries[number]['baseline'].relative_to(REPO))]['text'])
                          for number in args.queries}
        self.by_digest = {hashlib.sha256(text.encode()).hexdigest(): number for number, text in self.templates.items()}
        self.execution_threads = args.threads if execution_threads is None else execution_threads
        self.build_calls = 0
        self.applied = {}
        self.plan_calls = {}
        self.runtime = dict(database=str(database), side=side,
                            query_threads=args.threads if execution_threads is None else execution_threads,
                            database_threads=database_threads, single_connection=single,
                            access_mode='read-only' if side == 'baseline' else 'read-write',
                            dataset=args.dataset, skip_fill_maintainers=getattr(args, 'skip_fill_maintainers', False),
                            **engine_identity(args))
        os.environ['NEUG_DISABLE_INDEX_REWRITE'] = '1' if side == 'baseline' else '0'

    def literal(self, value):
        return self.node_indexes.sql_literal(value)

    def bind_window(self, text, params):
        # $s/$t and $arg0/$arg1 belong to the pattern_agg inner scope; only the
        # outer person and window arguments become typed literals.
        for name in BI15_BINDS:
            if name in params:
                text = text.replace('$' + name, self.literal(params[name]))
        return text

    def render(self, number, text, params):
        if number == 15:
            return self.bind_window(text, params)
        if number == 12:
            return text
        entry = self.entries[number]
        name = entry['baseline'].name
        if number in (2, 8, 16):
            display = {key: value.date().isoformat() if isinstance(value, dt.datetime) else value
                       for key, value in params.items()}
            rendered = self.node_indexes.render('bi%d' % number, display)['query']
            # The node-index renderer rewrites the query around the materialized
            # columns, so its output is the SQL both sides execute.
            return rendered
        display = self.display(params)
        if number == 19 and text.count('{}') == 2:
            # In the BI19 baseline the first city placeholder is the target city,
            # so the ordered key table for the retired optimized file does not fit.
            for key in ('city2Id', 'city1Id'):
                text = text.replace('{}', str(display[key]), 1)
            return text
        return self.render_workload.fill_bi_template(name, text, display)

    @staticmethod
    def display(params):
        return {key: value.date().isoformat() if isinstance(value, dt.datetime) else value
                for key, value in params.items()}

    def execute(self, text, params, timed=True):
        event = getattr(self.context, 'current_sample', {})
        profile = (self.side == 'optimized' and self.args.stage == 'optimized'
                   and getattr(self.args, 'profile_index_costs', False)
                   and timed and event.get('phase') == 'warmup')
        if not profile:
            return self._execute(text, params, timed)
        label = f"{event['query']}-parameter{event['parameter']}-warmup{event['iteration']}"
        directory = self.context.run / 'optimized' / 'rewrite-profiles'
        directory.mkdir(exist_ok=True)
        path = directory / (label + '.log')
        previous = {key: os.environ.get(key) for key in
                    ('NEUG_PROFILE_INDEX_REWRITE', 'NEUG_INDEX_REWRITE_PROFILE_LABEL')}
        os.environ.update(NEUG_PROFILE_INDEX_REWRITE='1', NEUG_INDEX_REWRITE_PROFILE_LABEL=label)
        sys.stderr.flush()
        saved = os.dup(2)
        try:
            with path.open('w') as handle:
                os.dup2(handle.fileno(), 2)
                result = self._execute(text, params, timed)
        finally:
            sys.stderr.flush()
            os.dup2(saved, 2)
            os.close(saved)
            for key, value in previous.items():
                if value is None: os.environ.pop(key, None)
                else: os.environ[key] = value
        durations = [float(value) for value in re.findall(
            r'NEUG_INDEX_REWRITE_PROFILE label=' + re.escape(label) + r' elapsed_us=([0-9.eE+-]+)',
            path.read_text())]
        self.common.emit(self.context.run / 'optimized' / 'rewrite-times.jsonl',
            dict(event, label=label, metric='v4_rewrite_and_post_boolean_normalization',
                 elapsed_us=sum(durations) if durations else None, invocations=len(durations),
                 invocation_us=durations, observed=bool(durations),
                 missing_reason=None if durations else 'no native timing event; cache or no V4 pass',
                 excludes='computation-prefix and partial-count rewrites, parsing, binding, execution',
                 collection_phase='warmup only', raw_log=str(path)))
        return result

    def _execute(self, text, params, timed=True):
        text = self.part.strip(text)
        if text.upper().startswith('EXPLAIN '):
            # The NeuG execution API does not provide EXPLAIN. Report the live
            # materialization catalog instead of adding an unmeasured query.
            return 0.0, self.common.canonical([{'check': 'materialization catalog', 'indexes': self.catalog(),
                                                'physical_plan_checked': False,
                                                'reason': 'NeuG EXPLAIN API unavailable'}])
        number = self.by_digest.get(hashlib.sha256(text.encode()).hexdigest())
        if number is not None:
            text = self.render(number, text, params)
            if number == 15 and re.search(r'\b(?:ALTER|SET|FILL)\b', text, re.I):
                raise RuntimeError('the timed BI15 input must contain only the online read query')
        needed = set(re.findall(r'\$([A-Za-z_]\w*)', text))
        bindings = {key: value for key, value in params.items() if key in needed}
        saved = []
        handle = None
        if self.args.capture_plans and number is not None:
            directory = self.context.run / self.side / 'plans'
            directory.mkdir(exist_ok=True)
            self.plan_calls[number] = self.plan_calls.get(number, 0) + 1
            path = directory / ('BI%d-call%d.log' % (number, self.plan_calls[number]))
            path.with_suffix('.cypher').write_text(text + '\n')
            sys.stdout.flush()
            sys.stderr.flush()
            saved = [(fd, os.dup(fd)) for fd in (1, 2)]
            handle = path.open('w')
            for fd, _ in saved:
                os.dup2(handle.fileno(), fd)
        try:
            before = time.perf_counter()
            rows = list(self.conn.execute(text, parameters=bindings))
            elapsed = time.perf_counter() - before
        finally:
            if handle is not None:
                sys.stdout.flush()
                sys.stderr.flush()
                for fd, old in saved:
                    os.dup2(old, fd)
                    os.close(old)
                handle.close()
        return elapsed, self.common.canonical(rows)

    def catalog(self):
        return list(self.conn.execute('CALL SHOW_INDEXES() RETURN *'))

    def unregister(self, predicate):
        for row in self.catalog():
            if predicate(row):
                list(self.conn.execute('CALL DROP_INDEX(%s,%s) RETURN *' % (self.literal(row[0]), self.literal(row[1]))))

    def reopen(self, threads):
        """Checkpoint before changing operator parallelism; outside query timers."""
        from neug.database import Database
        started = time.perf_counter()
        self.conn.close()
        self.db.close()
        closed = time.perf_counter()
        self.db = Database(self.runtime['database'], mode='w', max_thread_num=threads,
                           checkpoint_on_close=True)
        self.conn = self.db.connect()
        self.execution_threads = threads
        self.common.emit(self.context.run / 'optimized' / 'index-build-transitions.jsonl',
            dict(target_threads=threads, checkpoint_close_seconds=closed-started,
                 open_seconds=time.perf_counter()-closed,
                 context=getattr(self.context, 'current_setup', {})))

    def select_execution_threads(self, threads):
        if getattr(self.args, 'single_connection', False):
            self.conn.threads = threads
            self.execution_threads = threads
            return
        self.reopen(threads)

    def setup(self, source, params=None):
        assert self.side == 'optimized', 'materialization setup is forbidden on baseline'
        enabled = self.args.stage == 'optimized' and (getattr(self.args, 'profile_index_costs', False) or getattr(self.args, 'single_connection', False))
        if not enabled:
            return self._setup(source, params)
        original_threads = self.execution_threads
        if original_threads != self.args.setup_threads:
            self.select_execution_threads(self.args.setup_threads)
        self.build_calls += 1
        number, parameterized = self.roles[source['path']]
        event = dict(query_number=number, build_call=self.build_calls,
                     parameterized=parameterized, source=source['path'],
                     parameters=self.display(params or {}))
        native = self.conn
        previous = {key: os.environ.get(key) for key in ('NEUG_PROFILE_FILL', 'NEUG_FILL_PROFILE_LABEL')}
        os.environ['NEUG_PROFILE_FILL'] = '1'
        self.conn = SetupTimingConnection(native, self, event)
        try:
            return self._setup(source, params)
        finally:
            self.conn = native
            for key, value in previous.items():
                if value is None: os.environ.pop(key, None)
                else: os.environ[key] = value
            if original_threads != self.execution_threads:
                self.select_execution_threads(original_threads)

    def _setup(self, source, params=None):
        assert self.side == 'optimized', 'materialization setup is forbidden on the baseline database'
        params = params or {}
        number, parameter = self.roles[source['path']]
        os.environ['NEUG_DISABLE_INDEX_REWRITE'] = '1'
        try:
            if parameter and number in (2, 8, 16):
                self.node_indexes.apply_setup(self.conn, self.node_indexes.render('bi%d' % number,
                                                                                  self.display(params)), self.split)
                return
            text = source['text']
            if parameter and number == 15:
                before = retained_catalog(self.catalog())
                # The retired BI15_WINDOW_SUM carrier keeps its table: dropping
                # it invalidates shared state during teardown. Unregistering its
                # FILL keeps it out of query rewriting.
                self.unregister(lambda row: str(row[0]).upper() == 'BI15_WINDOW_SUM' or window_index(row))
                text = self.bind_window(text, params)
                statements = [statement for statement in self.split(text) if self.part.strip(statement)]
                fills = sum(self.part.strip(statement).upper().startswith('FILL ') for statement in statements)
                if fills != 1:
                    raise RuntimeError('each BI15 window must execute exactly one FILL, got %d' % fills)
                for statement in statements:
                    list(self.conn.execute(statement))
                current = self.catalog()
                if retained_catalog(current) != before or sum(1 for row in current if window_index(row)) != 1:
                    raise RuntimeError('BI15 window setup changed the shared catalog or registered no window index')
                return
            if parameter and number in (12, 13):
                column = 'bi%dMessageCount' % number
                self.unregister(lambda row, column=column: str(row[0]).upper() == 'PERSON'
                                and column in {value.strip() for value in str(row[3]).strip('[]').split(',')})
                display = self.display(params)
                if number == 13:
                    text = text.replace('{}', display['endDate'])
                else:
                    text = Template(text).substitute(
                        startDate='TIMESTAMP(' + self.literal(params['startDate'].isoformat(sep=' ',
                                                                                           timespec='milliseconds')) + ')',
                        lengthThreshold=self.literal(params['lengthThreshold']),
                        languages='[' + ','.join(self.literal(value) for value in params['languages']) + ']')
            for statement in self.split(text):
                statement = self.part.strip(statement)
                if not statement:
                    continue
                if parameter or self.claim(statement):
                    list(self.conn.execute(statement))
        finally:
            os.environ['NEUG_DISABLE_INDEX_REWRITE'] = '0'

    def claim(self, statement):
        """Skip a statement this connection already applied; conflicting FILL targets must fail."""
        normalized = ' '.join(statement.split())
        match = FILL_TARGET.match(statement)
        key = 'target:' + match.group(1).lower() if match else 'text:' + normalized
        applied = self.applied.get(key)
        if applied is not None:
            if match and applied != normalized:
                raise RuntimeError('two index files claim FILL target %s with different definitions'
                                   % match.group(1).lower())
            return False
        self.applied[key] = normalized
        return True

    def graph_counts(self):
        counts = {label: list(self.conn.execute('MATCH(n:%s) RETURN count(n)' % label))[0][0]
                  for label in GRAPH_LABELS['node']}
        counts.update({label: list(self.conn.execute('MATCH()-[r:%s]->() RETURN count(r)' % label))[0][0]
                       for label in GRAPH_LABELS['relationship']})
        return counts

    def close(self):
        # Match the NeuG adapter teardown: close the connection, then the database,
        # keeping both references alive so the engine destructors run once.
        self.conn.close()
        self.db.close()


def bind_protocol(context):
    """Point the Exp-1 Part1 measurement loop at the Exp-6 registry and plan."""
    args, part = context.args, context.part
    part.EXCLUDED['neug'] = tuple(q for q in ALL_QUERIES if q not in args.queries)
    part.source_file = lambda system, kind, number: context.entries[number][kind]
    part.index_file = lambda system, number, is_parameter=False: (
        context.parameter[number] if number == 15 or is_parameter else context.static[number][0])
    # Static setup builds exactly the registry's files, never other files in the folder.
    part.index_files = lambda system, number: list(context.static.get(number, []))
    part.execute_query = lambda engine, text, params, timed=True: engine.execute(text, params, timed=timed)
    part.STATIC['neug'] = tuple(number for number in context.static if number in args.queries or
                                not args.restrict_plan)
    part.DYNAMIC = tuple(number for number in context.parameter if number in args.queries or not args.restrict_plan)


def query_protocol(args, number):
    return getattr(args, 'query_protocol', {}).get(str(number),
        dict(cases=args.cases, warmups=args.warmups, repetitions=args.repetitions))


def protocol_parameters(args, number):
    """Sample indexes measured for one query: an explicit list, else the first `cases`."""
    spec = query_protocol(args, number)
    return list(spec.get('parameters', range(1, spec['cases'] + 1)))


def sample_keys(args):
    return {(f'BI{q}', phase, iteration, parameter) for q in args.queries
            for parameter in protocol_parameters(args, q)
            for phase, count in [('warmup', query_protocol(args, q)['warmups']),
                                 ('performance', query_protocol(args, q)['repetitions'])]
            for iteration in range(1, count + 1)}


def measure_arguments(context):
    args = context.args
    return SimpleNamespace(cases=args.cases, warmups=args.warmups, repetitions=args.repetitions,
                           query_protocol=getattr(args, 'query_protocol', {}), resume=False, defer_queries=(), measure_queries=(), dataset=args.dataset,
                           setup_queries=args.queries if args.restrict_plan else ALL_QUERIES)


def progress_hook(context):
    args, run = context.args, context.run
    existing = run / args.stage / 'samples.jsonl'
    counters = {'completed': len(existing.read_text().splitlines()) if existing.exists() else 0,
                'expected': len(sample_keys(args))}
    write_json(run / 'progress.json', dict(stage=args.stage, scale=args.scale, **counters))
    original = context.part.common.emit

    def emit(path, record):
        original(path, record)
        if path.name == 'execution.jsonl':
            if record.get('event') == 'query-start': context.current_sample = record
            if record.get('event') == 'index-build-start': context.current_setup = record
        if path.name != 'samples.jsonl':
            return
        counters['completed'] += 1
        line = '%s %s/%s parameter=%d %s iteration=%d seconds=%.6f rows=%d completed=%d/%d' % (
            args.scale, args.stage, record['query'], record['parameter'], record['phase'], record['iteration'],
            record['seconds'], len(record['rows']), counters['completed'], counters['expected'])
        with (run / 'progress.log').open('a') as handle:
            handle.write(line + '\n')
        print(line, flush=True)
        write_json(run / 'progress.json', {'stage': args.stage, 'scale': args.scale,
                                           'completed': counters['completed'], 'expected': counters['expected'],
                                           'latest': {key: value for key, value in record.items() if key != 'rows'}})

    context.counters = counters
    context.part.common.emit = emit


def session_environment(context, output, verbose_plans=False):
    args = context.args
    for key in ('TMPDIR', 'TMP', 'TEMP'):
        os.environ[key] = str(context.run / 'tmp')
    sys.dont_write_bytecode = True
    os.environ.update(PYTHONDONTWRITEBYTECODE='1', XDG_CACHE_HOME=str(context.run / 'cache'),
                      PYTHONPYCACHEPREFIX=str(context.run / 'cache'),
                      GLOG_v='2' if verbose_plans or args.capture_plans else '0', GLOG_log_dir=str(output / 'logs'))
    os.environ.pop('DEBUG', None)
    os.environ['NEUG_PROFILE_INDEX_REWRITE'] = '0'
    os.environ['NEUG_PROFILE_FILL'] = '0'
    os.environ['NEUG_BENCHMARK_SKIP_FILL_MAINTAINERS'] = '1' if getattr(args, 'skip_fill_maintainers', False) else '0'
    os.environ.pop('NEUG_INDEX_REWRITE_ALLOW_TARGETS', None)
    os.environ['NEUG_KEEP_EMPTY_FILL_INDEX'] = '1'
    if args.capture_plans:
        os.environ['GLOG_logtostderr'] = '1'
    (output / 'logs').mkdir(parents=True, exist_ok=True)
    (context.run / 'tmp').mkdir(exist_ok=True)
    (context.run / 'cache').mkdir(exist_ok=True)
    handle = (output / 'driver.log').open('w', buffering=1)
    os.dup2(handle.fileno(), 1)
    os.dup2(handle.fileno(), 2)


def run_record(context):
    args, files = context.args, context.files
    in_place = getattr(args, 'in_place_baseline', False)
    return {'experiment': args.experiment, 'system': 'neug', 'dataset': args.dataset, 'scale': args.scale,
            'purpose': args.purpose, 'queries': list(args.queries), 'cases': args.cases,
            'warmups': args.warmups, 'repetitions': args.repetitions, 'threads': args.threads,
            'setup_threads': args.setup_threads,
            'schedule': 'parameter-major-build-once',
            'query_protocol': getattr(args, 'query_protocol', {}),
            'capture_plans': args.capture_plans, 'timing_includes_plan_logging': args.capture_plans,
            'order': ['all baseline', 'index setup', 'all optimized'],
            'contract': 'one SQL text per query; baseline disables and optimized enables the automatic index rewrite',
            'root_dir': str(args.root_dir), 'source_db': str(args.source_db),
            'database_root': str(args.source_db if in_place else database_root(context)),
            'baseline_database_mode': 'in-place-read-only' if in_place else 'isolated-copy',
            'registry': str(args.docs_root / 'NeuG/queries/automatic-selected.json'),
            'parameter_source': str(context.parameter_path),
            'parameter_source_sha256': hashlib.sha256(context.parameter_path.read_bytes()).hexdigest(),
            'expected_counts': expected_counts(args.dataset),
            'static_index_plan': {str(key): [str(path.relative_to(REPO)) for path in value]
                                  for key, value in context.static.items()},
            'parameter_index_plan': {str(key): str(value.relative_to(REPO)) for key, value in context.parameter.items()},
            'index_collection': context.collection,
            'identity': engine_identity(args),
            'query_files': {key: value['sha256'] for key, value in files.items()},
            'bi15': {'timed_sql': 'online weight, no timed ALTER or SET', 'window_property': BI15_WINDOW_PROPERTY,
                     'plan_evidence': 'VLOG(2) selected plan in bi15-evidence'},
            'command': sys.argv}


def stage_baseline(context):
    args, run = context.args, context.run
    output = run / 'baseline'
    databases = database_root(context)
    in_place = getattr(args, 'in_place_baseline', False)
    baseline_database = args.source_db if in_place else databases / 'baseline'
    if args.resume_baseline:
        previous = json.loads((run / 'run.json').read_text())
        current = run_record(context)
        policy = json.loads(args.resume_policy.read_text())
        for key in ('runner_sha256', 'protocol_sha256'):
            if (policy['previous_identity'][key] != previous['identity'][key] or
                    policy['current_identity'][key] != current['identity'][key]):
                raise RuntimeError('resume policy hash mismatch: ' + key)
        for key, value in previous.items():
            if (key == 'queries' and current[key] != value
                    and policy.get('requested_queries') == current[key]
                    and set(current[key]) <= set(value)):
                continue
            if key not in ('identity', 'command', 'query_protocol') and current.get(key) != value:
                raise RuntimeError('resume changes input: ' + key)
        for key, value in previous['identity'].items():
            if key not in ('runner_sha256', 'protocol_sha256') and current['identity'].get(key) != value:
                raise RuntimeError('resume changes engine identity: ' + key)
        if policy['query_protocol'] != args.query_protocol:
            raise RuntimeError('resume schedule differs from authorized policy')
        if (run / 'baseline-complete.json').exists() or (run / 'optimized').exists():
            raise RuntimeError('resume-baseline requires an unfinished baseline')
        if previous.get('baseline_database_mode', 'isolated-copy') != run_record(context)['baseline_database_mode']:
            raise RuntimeError('resume changes the baseline database mode')
        if Path(previous['database_root']).resolve() != baseline_database.resolve():
            raise RuntimeError('resume changes the baseline database path')
        records = [json.loads(line) for line in (output/'samples.jsonl').read_text().splitlines()]
        keys = [(r['query'], r['phase'], r['iteration'], r['parameter']) for r in records]
        if len(set(keys)) != len(keys) or not set(keys) <= sample_keys(args):
            raise RuntimeError('resume samples do not match requested schedule')
        # Only complete parameter groups survive a process restart. Warm caches
        # and materialization state from a partial group cannot be assumed.
        expected = sample_keys(args)
        groups = {(k[0], k[3]) for k in keys}
        incomplete = {g for g in groups if not {k for k in expected if (k[0], k[3]) == g} <= set(keys)}
        discarded = [r for r in records if (r['query'], r['parameter']) in incomplete]
        if discarded:
            write_json(output/'interrupted-parameter-samples.json', discarded)
            records = [r for r in records if (r['query'], r['parameter']) not in incomplete]
            (output/'samples.jsonl').write_text(''.join(json.dumps(r)+'\n' for r in records))
        write_json(run/'run-before-resume.json', previous)
        write_json(run/'resume-policy-applied.json', policy)
        write_json(run/'run.json', current)
        if (output/'driver.log').exists():
            (output/'driver.log').rename(output/'driver-before-resume.log')
        session_environment(context, output)
    else:
        output.mkdir(parents=True)
        session_environment(context, output)
        if in_place:
            if (args.source_db / 'neugdb.lock').exists():
                raise RuntimeError('source database must be offline before in-place baseline measurement')
            write_json(run / 'database-mode.json', {
                'mode': 'in-place-read-only', 'database': str(args.source_db),
                'copy_created': False, 'optimized_copy_created': False,
                'checkpoint_on_close': False})
        else:
            databases.mkdir(exist_ok=True)
            existing = any((databases / side).exists() for side in ('baseline', 'optimized'))
            if args.experiment == 'exp-1' and existing:
                if not args.reuse_static_indexes or not args.single_connection:
                    raise RuntimeError('Part1 databases already exist; explicit static reuse is required')
                receipts = {}
                for name, source in (('baseline', args.source_db), ('optimized', databases / 'baseline')):
                    target = databases / name
                    receipt = target.parent / (name + '-copy.json')
                    if not target.is_dir() or not receipt.is_file() or (target / 'neugdb.lock').exists():
                        raise RuntimeError('existing database is missing, active or lacks provenance: ' + str(target))
                    value = json.loads(receipt.read_text())
                    if Path(value['source']).resolve() != source.resolve() or Path(value['destination']).resolve() != target.resolve():
                        raise RuntimeError('existing database provenance mismatch: ' + str(target))
                    receipts[name] = value
                write_json(run / 'database-reuse.json', {'mode': 'explicit static reuse; fresh baseline samples',
                           'receipts': receipts, 'baseline_catalog_and_counts_checked_below': True})
            else:
                if (args.source_db / 'neugdb.lock').exists():
                    raise RuntimeError('source database must be offline before copying')
                args.part.copy_database(args.source_db, databases / 'baseline')
                args.part.copy_database(databases / 'baseline', databases / 'optimized')
        write_json(run / 'run.json', run_record(context))
        write_json(run / 'queries.json', context.files)
        (run / 'query-sources').mkdir()
        for item in context.files.values():
            (run / 'query-sources' / (item['sha256'] + '.cypher')).write_text(item['text'])
        with (run / 'parameters.csv').open('w', newline='') as handle:
            writer = csv.DictWriter(handle, fieldnames=list(context.rows[0]), delimiter='|')
            writer.writeheader()
            writer.writerows(context.rows)
    progress_hook(context)
    side = NeuGSide(context, baseline_database, 'baseline')
    try:
        if side.catalog():
            raise RuntimeError('the baseline database must contain no materializations: %s' % side.catalog())
        write_json(output / 'graph-counts.json', side.graph_counts())
        counts = [side.execute('MATCH(n) RETURN count(n)', {}, timed=False)[1][0][0],
                  side.execute('MATCH()-[r]->() RETURN count(r)', {}, timed=False)[1][0][0]]
        if counts != expected_counts(args.dataset):
            raise RuntimeError('graph size mismatch: %s != %s' % (counts, expected_counts(args.dataset)))
        side.runtime['dataset_counts'] = counts
        context.part.measure(side, measure_arguments(context), context.rows, context.files, output)
    finally:
        side.close()
    if context.counters['completed'] != context.counters['expected']:
        raise RuntimeError('baseline samples incomplete: %s' % context.counters)
    write_json(run / 'baseline-complete.json', {'completed': context.counters['completed'],
                                                'expected': context.counters['expected'], 'baseline_indexes': 0,
                                                'graph_counts': counts, 'optimized_started': False})
    print('BASELINE COMPLETE %s %d samples' % (args.dataset, context.counters['completed']), flush=True)


def child_command(context, stage):
    args = context.args
    command = [sys.executable, '-B', str(Path(__file__).resolve()), '--scale', args.scale, '--stage', stage,
               '--experiment', args.experiment, '--run-id', args.run_id, '--root-dir', str(args.root_dir), '--docs-root', str(args.docs_root),
               '--build-dir', str(args.build_dir), '--engine-src', str(args.engine_src), '--purpose', args.purpose,
               '--queries', ','.join(map(str, args.queries)), '--cases', str(args.cases),
               '--warmups', str(args.warmups), '--repetitions', str(args.repetitions), '--threads', str(args.threads),
               '--setup-threads', str(args.setup_threads)]
    if args.skip_fill_maintainers:
        command += ['--skip-fill-maintainers']
    if args.single_connection:
        command += ['--single-connection']
    if args.reuse_static_indexes:
        command += ['--reuse-static-indexes']
    if args.query_protocol_file:
        command += ['--query-protocol-file', str(args.query_protocol_file)]
    if args.in_place_baseline:
        command += ['--in-place-baseline']
    if args.capture_plans:
        command += ['--capture-plans']
    if args.database_dir is not None:
        command += ['--database-dir', str(args.database_dir)]
    if args.python_deps:
        command += ['--python-deps', str(args.python_deps)]
    if args.source_db:
        command += ['--source-db', str(args.source_db)]
    return command


def stage_bi15_evidence(context):
    """Selected-plan proof for every measured BI15 window, outside the timing loop.

    Native VLOG must be enabled before the engine initialises its logger, and the
    diagnostic statements must never enter the timing tables, so the proof runs in
    its own process against an isolated copy of the optimized store.
    """
    args, run = context.args, context.run
    if 15 not in args.queries:
        raise RuntimeError('the BI15 plan proof requires BI15 in the query scope')
    evidence = run / 'bi15-evidence'
    evidence.mkdir(exist_ok=True)
    session_environment(context, evidence, verbose_plans=True)
    source = database_root(context) / 'optimized'
    if (source / 'neugdb.lock').exists():
        raise RuntimeError('the optimized store must be offline during the BI15 plan proof')
    target = evidence / 'database'
    args.part.copy_database(source, target)
    side = NeuGSide(context, target, 'optimized', execution_threads=args.setup_threads)
    windows, proof = [], []
    try:
        if args.reuse_static_indexes:
            saved = json.loads((run / 'optimized/static-build-catalog.json').read_text())
            expected = {json.dumps(row, sort_keys=True) for row in saved}
            actual = {json.dumps(row, sort_keys=True) for row in side.catalog()}
            if not expected or not expected <= actual:
                raise RuntimeError('diagnostic copy does not contain the audited static catalog')
        else:
            for number in sorted(context.static):
                for path in context.static[number]:
                    side.setup(context.files[str(path.relative_to(REPO))])
        for number in sorted(context.parameter):
            if number == 15:
                continue
            row = next(row for row in context.rows if row['query'] == 'bi-%d' % number)
            side.setup(context.files[str(context.parameter[number].relative_to(REPO))],
                       args.part.bindings(row, 'neug'))
        bi15 = {int(row['sample_index']): row for row in context.rows if row['query'] == 'bi-15'}
        for row in [bi15[index] for index in protocol_parameters(args, 15)]:
            number = int(row['sample_index'])
            params = args.part.bindings(row, 'neug')
            side.setup(context.files[str(context.parameter[15].relative_to(REPO))], params)
            log = evidence / 'logs' / ('window%d-plan.log' % number)
            saved = [os.dup(fd) for fd in (1, 2)]
            try:
                sys.stdout.flush()
                sys.stderr.flush()
                with log.open('w') as handle:
                    for fd in (1, 2):
                        os.dup2(handle.fileno(), fd)
                    side.execute(context.templates[15], params, timed=False)
            finally:
                sys.stdout.flush()
                sys.stderr.flush()
                for fd, old in zip((1, 2), saved):
                    os.dup2(old, fd)
                    os.close(old)
            text = log.read_text(errors='replace')
            if BI15_MARKER not in text or BI15_WINDOW_PROPERTY not in text:
                raise RuntimeError('BI15 window %d: the online window index did not match' % number)
            plans = [re.split(r'\n[IEWF]\d{8} ', part, maxsplit=1)[0] for part in text.split('Logical Plan:')[1:]]
            physical_plans = [re.split(r'\n[IEWF]\d{8} ', part, maxsplit=1)[0] for part in text.split('NEUG_PHYSICAL_PLAN')[1:]]
            logical_hit = any('RECURSIVE_EXTEND' in plan and BI15_WINDOW_PROPERTY in plan
                              and 'SET_PROPERTY' not in plan for plan in plans)
            physical_hit = any('ANY_WEIGHTED_SHORTEST' in plan and BI15_WINDOW_PROPERTY in plan
                               for plan in physical_plans)
            if not logical_hit and not physical_hit:
                raise RuntimeError('BI15 window %d: the selected weighted path does not read %s'
                                   % (number, BI15_WINDOW_PROPERTY))
            windows.append(number)
            proof.append({'window': number, 'plan_checked': True, 'logical_plan_hit': logical_hit,
                          'physical_plan_hit': physical_hit,
                          'log': str(log), 'log_sha256': hashlib.sha256(log.read_bytes()).hexdigest()})
    finally:
        side.close()
    write_json(evidence / 'proof.json', {'windows': windows, 'selected_plan_checked': True, 'diagnostic_only': True,
                                         'threads': args.setup_threads, 'diagnostic_only_threads': True, 'native_log_verbosity': 2,
                                         'library_sha256': side.runtime['library_sha256'],
                                         'parameter_sha256': hashlib.sha256((run / 'parameters.csv').read_bytes()).hexdigest(),
                                         'windows_detail': proof})
    print('BI15 PLAN PROOF COMPLETE', windows, flush=True)


def bi15_evidence_gate(context):
    run = context.run
    proof_path = run / 'bi15-evidence' / 'proof.json'
    expected = {'windows': protocol_parameters(context.args, 15),
                'library_sha256': engine_identity(context.args)['library_sha256'],
                'parameter_sha256': hashlib.sha256((run / 'parameters.csv').read_bytes()).hexdigest()}
    if proof_path.exists():
        proof = json.loads(proof_path.read_text())
        if any(proof.get(key) != value for key, value in expected.items()):
            raise RuntimeError('the recorded BI15 plan proof is stale; delete bi15-evidence/ and rerun the stage')
        return proof
    with (run / 'bi15-evidence-launch.log').open('w') as handle:
        subprocess.run(child_command(context, 'bi15-evidence'), stdout=handle, stderr=subprocess.STDOUT, check=True)
    proof = json.loads(proof_path.read_text())
    if any(proof.get(key) != value for key, value in expected.items()):
        raise RuntimeError('the BI15 plan proof does not cover every measured window')
    return proof


def apply_setup_policy(context, baseline):
    """Accept a precisely pinned setup-only revision for an already running baseline."""
    path = context.run / 'setup-policy.json'
    if not path.exists():
        return
    policy = json.loads(path.read_text())
    current_hash = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    if (policy.get('baseline_runner_sha256') != baseline['identity']['runner_sha256'] or
            policy.get('optimized_runner_sha256') != current_hash or
            policy.get('query_threads') != context.args.threads or
            not policy.get('baseline_path_unchanged')):
        raise RuntimeError('setup policy does not match the baseline and optimized runner identities')
    threads = policy['static_setup_threads']
    if type(threads) is not int or threads < 1:
        raise RuntimeError('invalid static setup thread count')
    context.args.setup_threads = threads
    context.args.profile_index_costs = policy.get('profile_index_costs', False)
    context.args.allow_runner_change = True
    context.args.runner_change_authority = str(path)


def build_static_indexes(context, output):
    """Build static FILLs with operator parallelism, then checkpoint before 1-thread queries."""
    args = context.args
    side = NeuGSide(context, database_root(context) / 'optimized', 'optimized',
                    execution_threads=args.setup_threads)
    try:
        if side.catalog():
            raise RuntimeError('parallel static setup requires a pristine optimized copy')
        if side.graph_counts() != json.loads((context.run / 'baseline/graph-counts.json').read_text()):
            raise RuntimeError('static setup input graph differs from baseline')
        write_json(output / 'static-build-runtime.json', dict(side.runtime, phase='static-build-only'))
        for number, path in [(n, p) for n, paths in context.static.items() for p in paths]:
            key = str(path.relative_to(REPO))
            event = {'query': 'BI%d' % number, 'path': key, 'phase': 'static-build',
                     'setup_threads': args.setup_threads, 'parameter_values': {}}
            context.part.common.emit(output / 'execution.jsonl', dict(event, event='index-build-start'))
            before = time.perf_counter()
            side.setup(context.files[key])
            record = dict(event, seconds=time.perf_counter()-before, status='PASS')
            context.part.common.emit(output / 'setup.jsonl', record)
            context.part.common.emit(output / 'execution.jsonl', dict(record, event='index-build-finish'))
        catalog = sorted(side.catalog(), key=repr)
        write_json(output / 'static-build-catalog.json', catalog)
    finally:
        side.close()
    return catalog


def stage_optimized(context):
    args, run = context.args, context.run
    if not (run / 'run.json').exists():
        raise RuntimeError('the baseline stage must initialize this run first: %s' % run)
    record = json.loads((run / 'run.json').read_text())
    apply_setup_policy(context, record)
    current = run_record(context)
    engine_policy_path = run / 'engine-policy.json'
    engine_policy = json.loads(engine_policy_path.read_text()) if engine_policy_path.exists() else None
    if engine_policy:
        for key in ('library_sha256', 'engine_dirty_diff_sha256', 'engine_commit'):
            if (engine_policy['baseline_identity'][key] != record['identity'][key]
                    or engine_policy['optimized_identity'][key] != current['identity'][key]):
                raise RuntimeError('engine policy identity mismatch: ' + key)
        if not engine_policy.get('skip_fill_maintainers') or record['identity']['engine_commit'] != current['identity']['engine_commit']:
            raise RuntimeError('only the explicitly audited maintainer toggle is allowed')
        args.skip_fill_maintainers = True
        args.single_connection = engine_policy.get('single_connection', False)
        args.reuse_static_indexes = engine_policy.get('reuse_static_indexes', False)
        write_json(run / 'engine-change.json', engine_policy)
    for key in ('experiment', 'root_dir', 'source_db', 'database_root', 'dataset', 'scale', 'purpose', 'queries', 'cases', 'warmups', 'repetitions', 'threads',
                'capture_plans', 'query_protocol', 'parameter_source_sha256', 'query_files', 'static_index_plan', 'parameter_index_plan'):
        if record[key] != current[key]:
            raise RuntimeError('%s changed after the baseline stage; use a new --run-id' % key)
    if not (run / 'baseline-complete.json').exists():
        raise RuntimeError('complete the baseline stage before measuring optimized')
    for key in ('library_sha256', 'runner_sha256', 'protocol_sha256', 'renderer_sha256', 'docs_commit', 'engine_commit', 'engine_dirty_diff_sha256'):
        recorded, now = record['identity'][key], current['identity'][key]
        if recorded == now:
            continue
        if engine_policy and key in ('library_sha256', 'engine_dirty_diff_sha256'):
            continue
        # Only the runner file may change without re-measuring the baseline, and only when the
        # operator states the edit did not touch the baseline path. Engine and input hashes stay strict.
        if key == 'runner_sha256' and args.allow_runner_change:
            note = ('the baseline stage measured with the recorded hash; confirm the changed code affects '
                    'only setup or the optimized path before publishing the pairing')
            write_json(run / 'runner-change.json', {'baseline_sha256': recorded, 'optimized_sha256': now,
                                                    'approved_by': getattr(args, 'runner_change_authority', '--allow-runner-change'), 'note': note})
            continue
        raise RuntimeError('%s changed after the baseline stage; use a new --run-id' % key)
    output = run / 'optimized'
    if args.reuse_static_indexes and (not args.single_connection or not (output/'static-build-catalog.json').exists()
            or set(p.name for p in output.iterdir()) - {'static-build-catalog.json', 'static-source.json'}):
        raise RuntimeError('static reuse needs an audited catalog and a fresh measurement directory')
    output.mkdir(exist_ok=args.reuse_static_indexes)
    session_environment(context, output)
    progress_hook(context)
    static_catalog = (json.loads((output/'static-build-catalog.json').read_text()) if args.reuse_static_indexes else
                      build_static_indexes(context, output) if args.setup_threads > args.threads and not args.single_connection else None)
    side = NeuGSide(context, database_root(context) / 'optimized', 'optimized')
    try:
        catalog = side.catalog()
        write_json(output / 'catalog-before.json', catalog)
        if static_catalog is None and catalog:
            raise RuntimeError('the optimized copy must start without materializations: %s' % catalog)
        if static_catalog is not None:
            saved = {json.dumps(row, sort_keys=True) for row in static_catalog}
            actual = {json.dumps(row, sort_keys=True) for row in catalog}
            if (not saved <= actual if args.reuse_static_indexes else saved != actual):
                raise RuntimeError('static FILL catalog changed before timed queries')
        counts = side.graph_counts()
        write_json(output / 'graph-counts.json', counts)
        if counts != json.loads((run / 'baseline' / 'graph-counts.json').read_text()):
            raise RuntimeError('the optimized input graph differs from the measured baseline')
        static_plan = args.part.STATIC['neug']
        try:
            if static_catalog is not None:
                args.part.STATIC['neug'] = ()
            args.part.measure(side, measure_arguments(context), context.rows, context.files, output)
        finally:
            args.part.STATIC['neug'] = static_plan
    finally:
        side.close()
    if context.counters['completed'] != context.counters['expected']:
        raise RuntimeError('optimized samples incomplete: %s' % context.counters)
    result = acceptance(context)
    merge_scalability(args, run, result)
    write_json(run / 'progress.json', {'stage': 'completed', 'scale': args.scale, 'queries': list(args.queries),
                                       'samples_per_side': context.counters['expected'],
                                       'accepted_at': dt.datetime.now(dt.timezone.utc).isoformat()})
    passed = sum(row['correctness'] == 'PASS' for row in result)
    print('%s %s: %d/%d pairs; %s' % ('PASS' if passed == len(result) else 'PARTIAL', args.dataset,
                                      passed, len(result), run), flush=True)


def acceptance(context):
    args, run, common = context.args, context.run, context.part.common

    def read(side):
        samples = {}
        for line in (run / side / 'samples.jsonl').read_text().splitlines():
            row = json.loads(line)
            key = (row['query'], row['phase'], row['iteration'], row['parameter'])
            if key in samples:
                raise ValueError('duplicate sample: %s/%s' % (side, key))
            samples[key] = row
        expected = sample_keys(args)
        if set(samples) != expected:
            raise ValueError('sample identities differ from protocol: ' + side)
        return sorted(samples.values(), key=lambda row: (int(row['query'][2:]), row['parameter'],
                                                        0 if row['phase'] == 'warmup' else 1, row['iteration']))

    base, opt = read('baseline'), read('optimized')
    timed = lambda rows: [row for row in rows if row['phase'] == 'performance']
    mean = lambda rows: sum(row['seconds'] for row in timed(rows)) / len(timed(rows))
    result = []
    for number in args.queries:
        a = [row for row in base if row['query'] == 'BI%d' % number]
        b = [row for row in opt if row['query'] == 'BI%d' % number]
        spec = query_protocol(args, number)
        expected = spec['cases'] * (spec['warmups'] + spec['repetitions'])
        if len(a) != expected or len(b) != expected:
            raise ValueError('BI%d: incomplete samples' % number)
        for left, right in zip(a, b):
            for key in ('phase', 'iteration', 'parameter', 'parameters'):
                if left[key] != right[key]:
                    raise ValueError('BI%d: sample identity mismatch' % number)
            if not common.equal(left['rows'], right['rows']):
                raise ValueError('BI%d: baseline/optimized result mismatch: %s != %s'
                                 % (number, left['rows'][:3], right['rows'][:3]))
        per_parameter = []
        for index in protocol_parameters(args, number):
            one = [row for row in timed(a) if row['parameter'] == index]
            two = [row for row in timed(b) if row['parameter'] == index]
            per_parameter.append({'parameter': index, 'baseline_seconds': mean(one), 'optimized_seconds': mean(two),
                                  'speedup': mean(one) / mean(two), 'rows': len(one[0]['rows']),
                                  'empty': not one[0]['rows']})
        empty = [item['parameter'] for item in per_parameter if item['empty']]
        if args.dataset == 'bi-sf1' and number == 17 and empty:
            raise ValueError('SF1 BI17 parameter groups must all be nonempty: %s' % empty)
        result.append({'system': 'neug', 'dataset': args.dataset, 'scale': args.scale, 'query': 'BI%d' % number,
                       'variant': 'bi-' + VARIANTS.get(number, str(number)), 'parameter_groups': spec['cases'],
                       'parameters': protocol_parameters(args, number),
                       'baseline_seconds': mean(a), 'optimized_seconds': mean(b), 'speedup': mean(a) / mean(b),
                       'correctness': 'PASS', 'empty_parameter_groups': empty, 'per_parameter': per_parameter,
                       'purpose': 'protocol-validation' if args.purpose == 'validation' else 'formal-' + args.experiment.replace('-', '')})
    write_json(run / 'acceptance.json', result)
    fields = [key for key in result[0] if key != 'per_parameter']
    with (run / 'query-times.csv').open('w', newline='') as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, delimiter='|')
        writer.writeheader()
        writer.writerows([{key: value for key, value in row.items() if key != 'per_parameter'} for row in result])
    with (run / 'parameter-times.csv').open('w', newline='') as handle:
        writer = csv.DictWriter(handle, fieldnames=['dataset', 'query', 'parameter', 'baseline_seconds',
                                                   'optimized_seconds', 'speedup', 'rows', 'empty'], delimiter='|')
        writer.writeheader()
        for row in result:
            for item in row['per_parameter']:
                writer.writerow({'dataset': args.dataset, 'query': row['query'],
                                 **{key: value for key, value in item.items() if key != 'empty'},
                                 'empty': item['empty']})
    return result


def stage_merge(context):
    """Re-derive the purpose tables of a run that measured everything but did not merge.

    Post-processing only: no database is opened and no sample is touched, so the runner hash is
    not compared. The engine can die in its teardown right after acceptance.json is written, and
    re-running days of measurement to recover two summary files would be the wrong remedy.
    """
    args, run = context.args, context.run
    for name in ('run.json', 'progress.json', 'acceptance.json', 'parameter-times.csv'):
        if not (run / name).exists():
            raise RuntimeError('run %s is not accepted yet, %s is missing' % (run, name))
    record = json.loads((run / 'run.json').read_text())
    if (record['dataset'], record['purpose']) != (args.dataset, args.purpose):
        raise RuntimeError('run %s recorded %s/%s, not %s/%s'
                           % (run, record['dataset'], record['purpose'], args.dataset, args.purpose))
    progress = json.loads((run / 'progress.json').read_text())
    if progress.get('stage') != 'completed' and progress.get('completed') != progress.get('expected'):
        raise RuntimeError('run %s measured %s/%s samples; complete the optimized stage instead of merging'
                           % (run, progress.get('completed'), progress.get('expected')))
    result = json.loads((run / 'acceptance.json').read_text())
    failed = [row['query'] for row in result if row['correctness'] != 'PASS']
    if failed:
        raise RuntimeError('run %s has pairs that did not pass correctness: %s' % (run, ','.join(failed)))
    merge_scalability(args, run, result)


def merge_scalability(args, run, result):
    """One merged table per purpose, derived from every accepted scale run."""
    if args.experiment == 'exp-1':
        return  # Part1 publishes the accepted run table, never Exp6 scalability tables.
    root = args_purpose_root(args)
    index_path = root / 'scale-runs.json'
    fields = ['scale', 'dataset', 'query', 'parameter', 'baseline_seconds', 'optimized_seconds', 'speedup',
              'rows', 'empty']
    with (root / '.scale-runs.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        index = json.loads(index_path.read_text()) if index_path.exists() else {}
        entry = {'run': str(run), 'dataset': args.dataset, 'purpose': args.purpose,
                 'queries': sorted({int(row['query'][2:]) for row in result}),
                 'accepted_at': dt.datetime.now(dt.timezone.utc).isoformat()}
        # Re-merging the same run replaces its entry instead of stacking copies of it.
        entries = [row for row in index.get(args.scale, []) if row['run'] != str(run)]
        entries.append(entry)
        index[args.scale] = sorted(entries, key=lambda row: row['accepted_at'])[-8:]
        write_json(index_path, index)
        rows = {}
        for scale in SCALES:
            for record in index.get(scale, []):
                path = Path(record['run']) / 'parameter-times.csv'
                if not path.exists():
                    continue
                with path.open(newline='') as handle:
                    for row in csv.DictReader(handle, delimiter='|'):
                        rows['%s|%s|%s' % (scale, row['query'], row['parameter'])] = {'scale': scale, **row}
        with (root / 'scalability.csv').open('w', newline='') as handle:
            writer = csv.DictWriter(handle, fieldnames=fields, delimiter='|')
            writer.writeheader()
            writer.writerows([{key: row[key] for key in fields} for row in rows.values()])
        print('merged %d rows across scales %s into %s' % (len(rows), ','.join(sorted({row['scale'] for row in rows.values()})),
                                                           root / 'scalability.csv'), flush=True)
        fcntl.flock(lock, fcntl.LOCK_UN)


def database_root(context):
    if context.args.database_dir is not None:
        return context.args.database_dir
    return (context.args.purpose_root if context.args.experiment == 'exp-1' and context.args.purpose == 'formal'
            else context.run / 'databases')


def args_purpose_root(args):
    if args.experiment == 'exp-1':
        if args.purpose == 'validation':
            return args.root_dir / 'validation' / args.dataset / 'neug'
        return args.root_dir / 'experiments/exp1/part1/neug' / args.dataset
    return (args.root_dir / 'validation' / args.dataset / 'neug' / 'exp6' if args.purpose == 'validation'
            else args.root_dir / 'experiments' / 'exp6' / 'neug' / args.dataset)


def build_context(args):
    args.dataset = 'bi-' + args.scale
    args.purpose_root = args_purpose_root(args)
    args.run_id = args.run_id or dt.datetime.now().strftime('%Y%m%dT%H%M%S')
    run = args.purpose_root / 'runs' / args.run_id
    args.part = module('exp6_exp1_protocol', args.docs_root / 'experiments/_shared/scripts/benchmark/run_exp1_part1.py')
    entries = registry(args.docs_root)
    static, parameter = index_plan(entries)
    workload = module('exp6_neug_workload', args.docs_root / 'NeuG/scripts/benchmark/run_workload.py')
    collection = index_collection(args.docs_root, static, parameter,
                                  workload.split_cypher_statements, args.part.strip)
    rows, parameter_path = parameter_rows(args.docs_root, args.dataset,
                                          args.queries if args.restrict_plan else ALL_QUERIES)
    files, roles = {}, {}
    for number in (args.queries if args.restrict_plan else ALL_QUERIES):
        for kind in ('baseline', 'optimized'):
            path = entries[number][kind]
            files[str(path.relative_to(REPO))] = args.part.source(path)
    for number, path in [(n, p) for n, paths in static.items() for p in paths] + list(parameter.items()):
        key = str(path.relative_to(REPO))
        files[key] = args.part.source(path)
        roles[key] = (number, path in set(parameter.values()))
    context = SimpleNamespace(args=args, run=run, part=args.part, entries=entries, static=static,
                              parameter=parameter, collection=collection, rows=rows,
                              parameter_path=parameter_path, files=files,
                              roles=roles, counters=None, templates=None)
    context.templates = {number: args.part.strip(files[str(entries[number]['baseline'].relative_to(REPO))]['text'])
                         for number in args.queries}
    bind_protocol(context)
    for key, value in [('libneug.so', args.build_dir / 'src' / 'libneug.so'), ('engine source', args.engine_src),
                       ('parameter manifest', parameter_path)]:
        if not value.exists():
            raise RuntimeError('%s is missing: %s' % (key, value))
    if args.source_db is not None and not args.source_db.is_dir():
        raise RuntimeError('--source-db does not exist: %s' % args.source_db)
    return context


def parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--experiment', choices=('exp-1', 'exp-6'), default='exp-6')
    parser.add_argument('--scale', choices=SCALES, required=True)
    parser.add_argument('--stage', choices=('plan', 'baseline', 'bi15-evidence', 'optimized', 'merge'),
                        required=True)
    parser.add_argument('--run-id', default='', help='default: local timestamp; the baseline stage must create it')
    parser.add_argument('--root-dir', type=Path, required=True)
    parser.add_argument('--docs-root', type=Path, default=REPO)
    parser.add_argument('--build-dir', type=Path, required=True)
    parser.add_argument('--engine-src', type=Path, required=True)
    parser.add_argument('--database-dir', type=Path, help='independent database copies for validation only')
    parser.add_argument('--source-db', type=Path, help='offline NeuG BI baseline store; default '
                       '<root-dir>/benchmark-work/<scale>/neug/bi-baseline')
    parser.add_argument('--in-place-baseline', action='store_true',
                        help='Exp6 baseline only: open --source-db read-only without creating any database copy')
    parser.add_argument('--python-deps', type=Path, help='directory providing google.protobuf for the NeuG binding')
    parser.add_argument('--purpose', choices=('validation', 'formal'), default='formal')
    parser.add_argument('--queries', default='', help='comma-separated BI numbers; default covers all 17 registry queries')
    parser.add_argument('--cases', type=int, default=10)
    parser.add_argument('--warmups', type=int, default=1)
    parser.add_argument('--repetitions', type=int, default=3)
    parser.add_argument('--single-connection', action='store_true', help='select FILL/query threads per execute call without reopening')
    parser.add_argument('--reuse-static-indexes', action='store_true', help='reuse an audited static catalog, reinitialize parameter indexes and remeasure optimized')
    parser.add_argument('--skip-fill-maintainers', action='store_true', help='static benchmark only: disable maintenance registration, retain FILL and rewriting')
    parser.add_argument('--profile-index-costs', action='store_true', help='native FILL profiles and warmup-only V4 rewrite timing')
    parser.add_argument('--query-protocol-file', type=Path, help='explicit per-query sampling overrides')
    parser.add_argument('--resume-baseline', action='store_true')
    parser.add_argument('--resume-policy', type=Path, help='pinned source revisions permitting baseline resume')
    parser.add_argument('--setup-threads', type=int, default=1, help='static FILL operator threads; query threads stay unchanged')
    parser.add_argument('--threads', type=int, default=1)
    parser.add_argument('--capture-plans', action='store_true', help='validation: log selected plans for each measured call')
    parser.add_argument('--restrict-plan', action='store_true',
                        help='build only the indexes of the requested queries; the default builds the full '
                             'workload index set even for a measurement subset')
    parser.add_argument('--skip-bi15-evidence', action='store_true',
                        help='omit the BI15 physical-plan proof pass (only when it is already recorded)')
    parser.add_argument('--allow-runner-change', action='store_true',
                        help='accept a runner-only hash change after the baseline stage; engine, query, index '
                             'and parameter hashes stay strict, and the pair is recorded in runner-change.json')
    args = parser.parse_args(argv)
    requested = tuple(sorted({int(value) for value in args.queries.split(',') if value}))
    if any(number not in ALL_QUERIES for number in requested):
        parser.error('--queries must be a subset of %s' % ','.join(map(str, ALL_QUERIES)))
    args.queries = requested or ALL_QUERIES
    args.query_protocol = json.loads(args.query_protocol_file.read_text()) if args.query_protocol_file else {}
    for key, spec in args.query_protocol.items():
        counts = {name: value for name, value in spec.items() if name != 'parameters'}
        chosen = spec.get('parameters', list(range(1, spec.get('cases', 0) + 1)))
        if (key not in {str(q) for q in ALL_QUERIES} or set(counts) != {'cases','warmups','repetitions'}
                or any(type(v) is not int for v in counts.values()) or not 1 <= spec['cases'] <= 10
                or spec['warmups'] < 0 or spec['repetitions'] < 1
                or not isinstance(chosen, list) or any(type(v) is not int or not 1 <= v <= 10 for v in chosen)
                or len(set(chosen)) != len(chosen) or len(chosen) != spec['cases']):
            parser.error('invalid query protocol override')
    if args.resume_baseline and (args.stage != 'baseline' or not args.resume_policy):
        parser.error('baseline resume needs --stage baseline and --resume-policy')
    if args.in_place_baseline and (args.experiment != 'exp-6' or args.stage != 'baseline'):
        parser.error('--in-place-baseline requires --experiment exp-6 --stage baseline')
    if args.experiment == 'exp-1' and args.purpose == 'formal' and (args.scale != 'sf10' or
            (args.cases, args.warmups, args.repetitions) != (10, 1, 3) or args.restrict_plan):
        parser.error('formal Part1 requires SF10, ten groups, one warmup, three repetitions and full indexes')
    if args.capture_plans and args.purpose != 'validation':
        parser.error('--capture-plans is for validation; log overhead must not enter formal timing')
    if args.database_dir is not None and args.purpose != 'validation':
        parser.error('--database-dir is only available for validation')
    if not 1 <= args.cases <= 10 or args.warmups < 0 or args.repetitions < 1 or args.threads < 1 or args.setup_threads < 1:
        parser.error('invalid measurement protocol: --cases is 1..10, --warmups >= 0, --repetitions >= 1')
    for key in ('root_dir', 'docs_root', 'build_dir', 'engine_src', 'source_db', 'python_deps', 'database_dir'):
        value = getattr(args, key)
        if value is not None:
            setattr(args, key, value.expanduser().resolve())
    if args.source_db is None:
        args.source_db = args.root_dir / 'benchmark-work' / args.scale / 'neug' / 'bi-baseline'
    return args


def main():
    args = parse_args(sys.argv[1:])
    context = build_context(args)
    if args.stage == 'plan':
        print(json.dumps({'experiment': args.experiment, 'system': 'neug', 'dataset': args.dataset,
                          'purpose': args.purpose, 'queries': list(args.queries),
                          'protocol': {'cases': args.cases, 'warmups': args.warmups,
                                       'repetitions': args.repetitions, 'threads': args.threads,
                                       'query_protocol': args.query_protocol,
                                       'samples_per_side': len(sample_keys(args))},
                          'expected_counts': expected_counts(args.dataset), 'source_db': str(args.source_db),
                          'run': str(context.run), 'parameter_source': str(context.parameter_path),
                          'static_index_plan': {str(key): [str(path.relative_to(REPO)) for path in value]
                                                 for key, value in context.static.items()},
                          'parameter_index_plan': {str(key): str(value.relative_to(REPO))
                                                   for key, value in context.parameter.items()},
                          'index_collection': context.collection,
                          'query_files': {key: value['sha256'] for key, value in context.files.items()}}, indent=2))
        return
    if args.stage == 'baseline':
        if context.run.exists() and not args.resume_baseline:
            raise RuntimeError('this run already exists; choose a new --run-id: %s' % context.run)
        context.run.mkdir(parents=True, exist_ok=args.resume_baseline)
    if args.stage == 'merge' and not context.run.is_dir():
        raise RuntimeError('the merge stage needs the run directory of a finished batch: %s' % context.run)
    {'baseline': stage_baseline, 'bi15-evidence': stage_bi15_evidence, 'optimized': stage_optimized,
     'merge': stage_merge}[args.stage](context)


if __name__ == '__main__':
    # Ubuntu's apport exception hook loads apt's allocator into the native engine.
    # Preserve the original Python exception instead of masking it with a native crash.
    sys.excepthook = sys.__excepthook__
    main()
