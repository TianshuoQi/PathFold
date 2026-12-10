"""Validate generated and stored optimized queries against the target system.

Without a target (or with ``--text-only``), the script compares generated
text with the stored files. That mode
proves text provenance only. An index whose definition depends on the query
parameters is registered again for each parameter group, as the runners
rebuild it before each group. Execution mode runs the baseline, stored optimized file and
CICO's generated query on the indexed Neo4j/Kuzu target for every manifest
parameter group, and compares batched results and column names.

  python3 CICO/tests/optimized_provenance.py --system neo4j
  python3 CICO/tests/optimized_provenance.py --system neo4j \
      --uri bolt://127.0.0.1:7690 --workloads finbench tpch \
      --queries tcr-11 q18 --samples all --output report.json
  python3 CICO/tests/optimized_provenance.py --system kuzu \
      --store /path/to/indexed-kuzu --queries tcr-11 --samples all
"""
import argparse
import importlib.util
import json
import os
import re
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import kuzu_optimized_coverage as C  # noqa: E402
import workloads as W  # noqa: E402
from target_validation import neo4j_value, same  # noqa: E402

WORKLOADS = ('ldbc-bi', 'lsqb', 'finbench', 'hetionet', 'tpch')
# Index directories of the NeuG Exp-1 selection where it is not the query's own:
# BI19 reads the BI14 reply counts; BI4 and BI12 read ROOT_POST, defined with BI9.
INDEX_KEYS = {
    ('ldbc-bi', 'bi-19'): {'bi14'},
    ('ldbc-bi', 'bi-4'): {'bi4', 'bi9'},
    ('ldbc-bi', 'bi-12'): {'bi9'},
}

def normalized(text):
    return ' '.join(re.sub(r'//[^\n]*', '', text).split()).rstrip(';').strip()


STATE_COLUMN = re.compile(r'__neug_fill_state_n_rows_[0-9a-f]+')


def state_columns_renamed(text):
    """Number private state columns by first use. Their names hash the FILL
    text, so an index rebuilt for another parameter group gets another name;
    the stored query and the per-group build files keep the first group's."""
    names = {}
    return STATE_COLUMN.sub(lambda m: names.setdefault(m[0], f'__neug_fill_state_n_rows_{len(names)}'), text)


def type_signature(rows):
    width = max((len(row) for row in rows), default=0)
    return [tuple(type(row[i]).__name__ if i < len(row) else None for row in rows)
            for i in range(width)]


class KuzuReadTarget:
    """Read-only embedded Kuzu target (no database copy or write lock)."""

    def __init__(self, store, threads=4, buffer_pool_gb=16):
        import kuzu
        self.db = kuzu.Database(str(Path(store)), read_only=True,
                                buffer_pool_size=int(buffer_pool_gb * (1 << 30)))
        self.conn = kuzu.Connection(self.db, num_threads=threads)

    def run(self, cypher, params):
        result = self.conn.execute(cypher, parameters=params)
        names = list(result.get_column_names())
        rows = []
        while result.has_next():
            rows.append(result.get_next())
        result.close()
        return names, rows

    def explain(self, cypher, params):
        result = self.conn.execute('EXPLAIN ' + cypher, parameters=params)
        rows = []
        while result.has_next():
            rows.append(result.get_next())
        result.close()
        return rows

    def close(self):
        self.conn.close()
        self.db.close()


class Neo4jTarget:
    def __init__(self, uri, database, user, password):
        from neo4j import GraphDatabase
        self.driver = GraphDatabase.driver(uri, auth=(user, password) if user else None)
        self.database = database

    def run(self, cypher, params):
        with self.driver.session(database=self.database) as session:
            result = session.run(cypher, params)
            names = list(result.keys())
            rows = [list(record.values()) for record in result]
        return names, rows

    def explain(self, cypher, params):
        with self.driver.session(database=self.database) as session:
            summary = session.run('EXPLAIN ' + cypher, params).consume()
            plan = summary.plan
            return plan.get('args', {}).get('string-representation', str(plan))

    def close(self):
        self.driver.close()


def _params_for(text, params, convert):
    return {k: convert(v) for k, v in params.items() if '$' + k in text}


def execute(target, text, params, *, warmup=0, reps=1, explain=False):
    """Run once for correctness and optionally collect repeated wall times."""
    for _ in range(warmup):
        try:
            target.run(text, params)
        except Exception as exc:  # noqa: BLE001 - reported per candidate
            return {'status': 'EXEC_ERROR', 'error': f'{type(exc).__name__}: {exc}'[:1200],
                    'seconds': []}
    seconds, first, error = [], None, None
    for _ in range(reps):
        started = time.perf_counter()
        try:
            result = target.run(text, params)
            seconds.append(round(time.perf_counter() - started, 6))
            if first is None:
                first = result
        except Exception as exc:  # noqa: BLE001 - reported per candidate
            error = f'{type(exc).__name__}: {exc}'[:1200]
            break
    if error:
        return {'status': 'EXEC_ERROR', 'error': error, 'seconds': seconds}
    names, rows = first
    out = {
        'status': 'OK',
        'rows': len(rows),
        'columns': names,
        'types': type_signature(rows),
        'head': repr(rows[:3])[:1200],
        'seconds': seconds,
        'seconds_median': round(statistics.median(seconds), 6),
        'raw_rows': rows,
    }
    if explain:
        try:
            out['plan'] = target.explain(text, params)
        except Exception as exc:  # noqa: BLE001
            out['plan_error'] = f'{type(exc).__name__}: {exc}'[:800]
    return out


def compare_result(baseline, candidate):
    if baseline.get('status') != 'OK':
        return {'status': 'EXEC_ERROR', 'reason': 'baseline did not execute'}
    if candidate.get('status') != 'OK':
        return {'status': candidate.get('status', 'EXEC_ERROR'), 'reason': candidate.get('error')}
    rows_equal = same(baseline['raw_rows'], candidate['raw_rows'])
    columns_equal = baseline['columns'] == candidate['columns']
    types_equal = baseline['types'] == candidate['types']
    status = 'OK' if rows_equal and columns_equal and types_equal else 'WRONG'
    return {
        'status': status,
        'rows_equal': rows_equal,
        'columns_equal': columns_equal,
        'types_equal': types_equal,
    }


def public_result(result, comparison=None):
    return {k: v for k, v in {**result, **(comparison or {})}.items() if k != 'raw_rows'}


def _sample_indexes(spec, total):
    if spec == 'all':
        return list(range(total))
    count = int(spec)
    if count < 1:
        raise ValueError('--samples must be all or a positive integer')
    return list(range(min(count, total)))


class _TargetAdapter:
    """Accept the provenance target and the older ``query`` test double."""

    def __init__(self, target):
        self.target = target

    def run(self, text, params):
        method = self.target.run if hasattr(self.target, 'run') else self.target.query
        return method(text, params)

    def explain(self, text, params):
        if hasattr(self.target, 'explain'):
            return self.target.explain(text, params)
        raise AttributeError('target does not expose EXPLAIN')


_NEO4J_RUNNER = None


def _neo4j_runner():
    global _NEO4J_RUNNER
    if _NEO4J_RUNNER is None:
        path = W.DOCS / 'Neo4j/scripts/benchmark/run_workload.py'
        spec = importlib.util.spec_from_file_location('neo4j_run_workload_provenance', path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        _NEO4J_RUNNER = module
    return _NEO4J_RUNNER


def parameters_for(system, workload, baseline, source, sample):
    """Target-system parameter conversion.

    The shared workload module follows the Kuzu runner. Neo4j keeps FinBench's
    window parameters as epoch-millisecond integers and compares them directly
    with relationship timestamp integers, so using the Kuzu datetime values
    silently changes the baseline answer.
    """
    if system == 'neo4j' and workload == 'finbench':
        rw = _neo4j_runner()
        key = W._manifest_key(workload, W.query_name(baseline))[0]
        raw = W._manifest_rows(W.WORKLOADS[workload]['manifest'])[key][sample]
        ordered = [raw[name] for name in sorted(raw, key=lambda name: int(name.split('_')[1]))]
        number = int(key.split('_')[1])
        _, display = rw.parse_finbench_row(
            number, ordered, simple=W.query_name(baseline).startswith('tsr'))
        return {name: value for name, value in display.items() if '$' + name in source}
    return W.parameters(workload, str(baseline), source, sample)


def parameter_dependent(workload, keys):
    """True when an index script of `keys` takes values from the query parameters
    (the condition under which register_indexes fills it from a manifest row)."""
    root = W.DOCS / 'NeuG/queries/index' / workload
    for key in keys:
        directory = root / key
        if not directory.is_dir():
            continue
        for path in C.index_scripts(directory):
            text = path.read_text()
            if (path.name == 'parameter.cypher' or '{}' in text
                    or C.PARAMETER.search(C.strip_comments(text))):
                return True
    return False


def validate_optimized_query(target, system, workload, stored, baseline, keys,
                             *, samples=None, text_only=False, warmup=0, timing_reps=1,
                             explain=False, allow_partial=False):
    """Build one query-level report entry and its explicit failure messages."""
    stored, baseline = Path(stored), Path(baseline)
    source = baseline.read_text()
    manifest_samples = W.samples(workload, str(baseline))
    selected = _sample_indexes('all' if samples is None else samples, manifest_samples)
    convert = neo4j_value if system == 'neo4j' else (lambda value: value)
    target = _TargetAdapter(target)
    sample_rows, failures = [], []
    per_group = parameter_dependent(workload, keys)
    shared = None
    try:
        for sample in selected:
            if per_group or shared is None:
                if shared is not None:
                    shared.__exit__(None, None, None)
                shared = C.new_middleware(workload)
                mw = shared.__enter__()
                C.register_indexes(mw, workload, keys, sample=sample if per_group else 0)
            generation_params = W.parameters(workload, str(baseline), source, sample)
            params = parameters_for(system, workload, baseline, source, sample)
            rewritten = mw.execute(source, parameters=generation_params)
            generated_text, stored_text = normalized(rewritten.cypher), normalized(stored.read_text())
            if per_group:
                generated_text, stored_text = (state_columns_renamed(generated_text),
                                               state_columns_renamed(stored_text))
            same_text = rewritten.rewritten and generated_text == stored_text
            entry = {
                'sample': sample,
                'parameters': {k: str(v) for k, v in params.items()},
                'generated_reason': rewritten.reason,
                'generated_indexes': rewritten.indexes,
                'generated_specialized': rewritten.specialized,
                'generated_text_matches_stored': same_text,
            }
            if text_only:
                status = 'TEXT_ONLY_MATCH' if same_text else 'TEXT_ONLY_DIFFERENT'
                entry['status'] = status
                if status == 'TEXT_ONLY_DIFFERENT':
                    failures.append(f'{workload}/{stored.stem}#{sample}: {status}')
                sample_rows.append(entry)
                continue

            baseline_result = execute(target, source, _params_for(source, params, convert),
                                      warmup=warmup, reps=timing_reps, explain=explain)
            stored_result = execute(target, stored.read_text(),
                                    _params_for(stored.read_text(), params, convert),
                                    warmup=warmup, reps=timing_reps, explain=explain)
            generated_result = ({'status': 'NOT_REWRITTEN', 'reason': rewritten.reason}
                                if not rewritten.rewritten else
                                execute(target, rewritten.cypher,
                                        _params_for(rewritten.cypher, params, convert),
                                        warmup=warmup, reps=timing_reps, explain=explain))
            stored_cmp = compare_result(baseline_result, stored_result)
            generated_cmp = compare_result(baseline_result, generated_result)
            entry.update(
                baseline=public_result(baseline_result),
                stored=public_result(stored_result, stored_cmp),
                generated=public_result(generated_result, generated_cmp),
            )
            if generated_result.get('status') == 'NOT_REWRITTEN':
                status = 'NOT_REWRITTEN'
            elif stored_cmp['status'] != 'OK' or generated_cmp['status'] != 'OK':
                status = 'WRONG' if 'WRONG' in (
                    stored_cmp['status'], generated_cmp['status']) else 'EXEC_ERROR'
            elif not same_text:
                status = 'TEXT_DIFFERENT'
            else:
                status = 'OK'
            entry['status'] = status
            if status != 'OK':
                failures.append(f'{workload}/{stored.stem}#{sample}: {status}')
            sample_rows.append(entry)
    finally:
        if shared is not None:
            shared.__exit__(None, None, None)
    if len(selected) != manifest_samples and not allow_partial:
        failures.append(f'{workload}/{stored.stem}: checked {len(selected)}/{manifest_samples} manifest groups')
    status = ('TEXT_ONLY_OK' if all(
        r['status'] == 'TEXT_ONLY_MATCH' for r in sample_rows)
              else 'TEXT_ONLY_DIFFERENT') if text_only else ('OK' if not failures else 'FAILED')
    return {
        'workload': workload,
        'query': stored.stem,
        'index_directories': sorted(keys),
        'manifest_samples': manifest_samples,
        'checked_samples': 0 if text_only else len(selected),
        'status': status,
        'samples': sample_rows,
    }, failures


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--system', choices=('neo4j', 'kuzu'), required=True)
    parser.add_argument('--uri', help='Neo4j Bolt URI (execution mode)')
    parser.add_argument('--database', default='neo4j')
    parser.add_argument('--user', default=os.environ.get('CICO_NEO4J_USER'))
    parser.add_argument('--store', help='indexed Kuzu database (execution mode)')
    parser.add_argument('--threads', type=int, default=4)
    parser.add_argument('--buffer-pool-gb', type=int, default=16)
    parser.add_argument('--workloads', nargs='*', choices=WORKLOADS, default=list(WORKLOADS))
    parser.add_argument('--queries', nargs='*', help='query file stems (default: all)')
    parser.add_argument('--samples', default='all', help='all or a positive count')
    parser.add_argument('--warmup', type=int, default=1, help='untimed executions before timing')
    parser.add_argument('--timing-reps', type=int, default=1)
    parser.add_argument('--explain', action='store_true')
    parser.add_argument('--text-only', action='store_true',
                        help='provenance-only mode (the default without --uri or --store); '
                             'does not validate answers')
    parser.add_argument('--allow-partial', action='store_true',
                        help='permit fewer than all manifest groups (reported as incomplete)')
    parser.add_argument('--output', type=Path)
    args = parser.parse_args(argv)
    if args.warmup < 0 or args.timing_reps < 1:
        parser.error('--warmup must be non-negative and --timing-reps must be positive')
    if not (args.uri if args.system == 'neo4j' else args.store):
        args.text_only = True

    C.SYSTEM = args.system
    rows = []
    mode = 'text-only' if args.text_only else 'execute'
    target = None
    if not args.text_only:
        if args.system == 'kuzu':
            target = KuzuReadTarget(args.store, args.threads, args.buffer_pool_gb)
        else:
            target = Neo4jTarget(args.uri, args.database, args.user,
                                 os.environ.get('CICO_NEO4J_PASSWORD', ''))
    try:
        for workload in args.workloads:
            directory = W.DOCS / C.system_dir() / 'queries/optimized' / workload
            for stored in sorted(directory.glob('*.cypher')):
                name = stored.stem
                if args.queries and name not in args.queries:
                    continue
                baseline = C.baseline_file(workload, name)
                keys = INDEX_KEYS.get((workload, name), {C.index_key(workload, name)})
                entry, failures = validate_optimized_query(
                    target, args.system, workload, stored, baseline, keys,
                    samples=args.samples, text_only=args.text_only,
                    warmup=args.warmup, timing_reps=args.timing_reps, explain=args.explain,
                    allow_partial=args.allow_partial)
                rows.append(entry)
                print(f'{workload}/{name}: {entry["status"]} '
                      f'({entry["checked_samples"]}/{entry["manifest_samples"]} groups)'
                      + (f' failures={len(failures)}' if failures else ''), flush=True)
    finally:
        if target is not None:
            target.close()

    statuses = {}
    for row in rows:
        statuses[row['status']] = statuses.get(row['status'], 0) + 1
    report = {
        'system': args.system,
        'mode': mode,
        'validated_answers': mode == 'execute',
        'target': ({'store': str(Path(args.store).resolve())}
                   if args.system == 'kuzu' and args.store else
                   {'uri': args.uri, 'database': args.database}
                   if args.system == 'neo4j' and args.uri else None),
        'queries': rows,
        'summary': {
            'queries': len(rows),
            'query_samples': sum(r['checked_samples'] for r in rows),
            'statuses': statuses,
        },
    }
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, indent=1, ensure_ascii=False) + '\n')
    print(json.dumps(report['summary'], ensure_ascii=False))
    return 1 if any(status not in ('OK', 'TEXT_ONLY_OK') for status in statuses) else 0


if __name__ == '__main__':
    sys.exit(main())
