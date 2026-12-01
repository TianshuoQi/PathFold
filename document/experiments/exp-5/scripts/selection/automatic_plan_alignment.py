"""Keep only priced plans that the production automatic rewriter reproduces.

The generator prices explicit rewritten queries. At runtime only the original
query is submitted, and the implicit rewriter decides which registered indexes
it reads. A plan is kept when, in a compile-only catalog holding exactly the
plan's views, the rewriter prepares the original query, preserves its output
contract, and introduces reads of every one of those views and no others.
Baselines are never removed. No query or FILL is executed.
"""

import argparse
import concurrent.futures
import hashlib
import json
import os
import subprocess
from collections import Counter, defaultdict
from fractions import Fraction
from pathlib import Path

import yaml

from .check_automatic_rewrites import candidate_catalog


def _read(path):
    return json.loads(Path(path).read_text())


def _save(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + '\n')


def _digest(values):
    return hashlib.sha256(json.dumps(sorted(values)).encode()).hexdigest()[:24]


def _sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class Catalogs:
    def __init__(self, native, builds, schema, statistics, probe, timeout, *, materialized_pricing=None):
        self.candidates = {c['id']: c for c in native['candidates']}
        self.queries = {q['id']: q for q in native['input']['queries']}
        self.builds, self.schema = builds, schema
        self.statistics, self.probe, self.timeout = str(statistics), Path(probe), timeout
        self.materialized_pricing = materialized_pricing
        self.env = {**os.environ, 'LD_LIBRARY_PATH': str(self.probe.parent), 'NEUG_DISABLE_INDEX_REWRITE': '0'}
        self.env.pop('NEUG_INDEX_REWRITE_ALLOW_TARGETS', None)

    def run(self, folder, views, query_ids):
        """One compile-only catalog with exactly `views`; returns {query_id: row}."""
        folder = Path(folder)
        result_path = folder / 'result.json'
        if not result_path.is_file():
            folder.mkdir(parents=True, exist_ok=True)
            schema, definitions = self.schema, []
            for view in sorted(views):
                schema, definition = candidate_catalog(schema, self.candidates[view], self.builds[view])
                definitions.append({**definition, 'id': view})
            (folder / 'schema.yaml').write_text(yaml.safe_dump(schema, sort_keys=False))
            statistics = self.statistics
            if self.materialized_pricing and set(views) <= set(self.materialized_pricing['view_ids']):
                statistics = self.materialized_pricing['statistics']
            _save(folder / 'input.json', dict(stats_path=statistics, candidates=definitions,
                queries=[{k: self.queries[q][k] for k in ('id', 'cypher', 'parameter_types') if k in self.queries[q]}
                         for q in sorted(query_ids)]))
            with (folder / 'probe.log').open('w') as log:
                subprocess.run([str(self.probe), '--compile-only', '--schema', str(folder / 'schema.yaml'),
                                '--input', str(folder / 'input.json'), '--output', str(result_path)],
                               env=self.env, stdout=log, stderr=subprocess.STDOUT, timeout=self.timeout)
        if not result_path.is_file():
            raise ValueError('Compile-only probe produced no result in ' + str(folder))
        result = _read(result_path)
        unregistered = [c['id'] for c in result.get('candidates', []) if c.get('registered') is not True]
        rows = {}
        for row in result.get('queries', []):
            used = sorted(row.get('requires') or []) if row.get('automatic_rewrite_success') is True else []
            rows[row['id']] = dict(used=used, success=row.get('automatic_rewrite_success') is True,
                output_contract_preserved=row.get('output_contract_preserved') is True,
                failure_stage=row.get('failure_stage'), error=(row.get('error') or '')[:300],
                rewritten_work=(row.get('execution_cost') or {}).get('work'),
                search=row.get('index_rewrite_search'), unregistered=unregistered)
        return rows


def _parallel(catalogs, jobs, workers):
    """jobs: {key: (folder, views, query_ids)} -> {key: rows}"""
    out = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(catalogs.run, *job): key for key, job in jobs.items()}
        for done, future in enumerate(concurrent.futures.as_completed(futures), 1):
            out[futures[future]] = future.result()
            if done % 500 == 0:
                print(json.dumps(dict(alignment_catalogs_done=done, total=len(jobs))), flush=True)
    return out


def align(problem, catalogs, output, *, workers=6, families=None):
    """Return a copy of `problem` with plans the rewriter does not reproduce removed."""
    output = Path(output)
    groups = defaultdict(set)
    for query in problem['queries']:
        for plan in query['plans']:
            groups[tuple(sorted(plan['requires']))].add(query['id'])
    jobs = {views: (output / 'catalogs' / _digest(views), views, ids) for views, ids in groups.items()}
    observed = _parallel(catalogs, jobs, workers)
    aligned, rows = dict(problem, queries=[]), []
    reasons = Counter()
    per_family = defaultdict(Counter)
    for query in problem['queries']:
        kept = []
        for plan in query['plans']:
            views = tuple(sorted(plan['requires']))
            row = observed[views].get(query['id'])
            if row is None:
                reason = 'probe_missing_query'
            elif row['unregistered']:
                reason = 'view_registration_failed'
            elif not row['success']:
                reason = 'no_automatic_index_read' if row['failure_stage'] == 'no_index_read' else 'rewrite_failed:' + str(row['failure_stage'])
            elif not row['output_contract_preserved']:
                reason = 'output_contract_changed'
            elif row['used'] != list(views):
                reason = 'rewriter_uses_subset' if set(row['used']) < set(views) else 'rewriter_uses_other_views'
            else:
                reason = 'reproduced'
            reasons[reason] += 1
            family = (families or {}).get(query['id'], '?')
            per_family[family][reason] += 1
            rows.append(dict(query_id=query['id'], family=family, plan_id=plan['id'], requires=list(views),
                             model_cost=plan['cost'], status=reason, rewriter_used=row and row['used'],
                             rewriter_work=row and row['rewritten_work'],
                             error=row and row['error'], catalog=str(jobs[views][0])))
            if reason == 'reproduced':
                kept.append(plan)
        aligned['queries'].append(dict(query, plans=kept))
    report = dict(status='passed', policy='keep_plans_reproduced_by_production_automatic_rewriter',
        compile_only=True, executes_queries=False, baselines_removed=0,
        plans_before=sum(len(q['plans']) for q in problem['queries']),
        plans_after=sum(len(q['plans']) for q in aligned['queries']),
        catalogs=len(jobs), reasons=dict(reasons),
        per_family={f: dict(c) for f, c in sorted(per_family.items())}, rows=rows)
    return aligned, report


def model_choice(query, selected):
    selected = set(selected)
    best, cost = None, Fraction(str(query['baseline_cost']))
    for plan in query['plans']:
        if set(plan['requires']) <= selected and Fraction(str(plan['cost'])) < cost:
            best, cost = plan, Fraction(str(plan['cost']))
    return best, cost


def selected_alignment(problem, selections, catalogs, output, *, workers=6, families=None):
    """With all selected views installed, does the rewriter read what the model expects?"""
    output = Path(output)
    sets = sorted({tuple(sorted(s)) for s in selections})
    ids = [q['id'] for q in problem['queries']]
    jobs = {views: (output / 'selected' / _digest(views), views, ids) for views in sets if views}
    observed = _parallel(catalogs, jobs, workers)
    result = []
    for views in sets:
        rows = []
        for query in problem['queries']:
            best, cost = model_choice(query, views)
            expected = sorted(best['requires']) if best else []
            used = observed[views][query['id']]['used'] if views else []
            rows.append(dict(query_id=query['id'], family=(families or {}).get(query['id'], '?'),
                             model_views=expected, rewriter_views=used, model_cost=str(cost),
                             status='equal' if used == expected else 'different'))
        result.append(dict(selected=list(views), equal=sum(r['status'] == 'equal' for r in rows),
                           different=sum(r['status'] == 'different' for r in rows), rows=rows))
    return dict(status='passed' if all(r['different'] == 0 for r in result) else 'differences', selections=result)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True, help='ldbc_generated_experiment selection root')
    parser.add_argument('--engine', type=Path, required=True)
    parser.add_argument('--lineage', type=Path)
    parser.add_argument('--workers', type=int, default=6)
    parser.add_argument('--timeout', type=float, default=600)
    parser.add_argument('--selected', action='store_true', help='Audit the selected configurations instead')
    args = parser.parse_args(argv)
    root = args.root.resolve()
    source = root / 'source'
    families = {}
    if args.lineage:
        records = _read(args.lineage)['records']
        families = {r['query_id']: r['family'] for r in (records if isinstance(records, list) else records.values())}
    catalogs = Catalogs(_read(source / 'plans/native-enumeration.json'), _read(source / 'plans/native-builds.json'),
                        yaml.safe_load((source / 'prepare/schema.yaml').read_text()),
                        source / 'catalog/statistics.json', args.engine / 'check_index_rewrites', args.timeout)
    if args.selected:
        summary = _read(root / 'selection-summary.json')
        problem = _read(root / 'aligned/problem.json')
        report = selected_alignment(problem, [r['selected'] for r in summary if r.get('selected') is not None],
                                    catalogs, root / 'aligned', workers=args.workers, families=families)
        _save(root / 'aligned/selected-alignment.json', report)
        print(json.dumps({k: report[k] for k in ('status',)} | {'sets': [(len(s['selected']), s['equal'], s['different']) for s in report['selections']]}))
        return
    problem_path = root / 'estimated/problem.json'
    aligned, report = align(_read(problem_path), catalogs, root / 'aligned', workers=args.workers, families=families)
    report['input_sha256'] = {str(problem_path): _sha(problem_path), str(args.engine / 'libneug.so'): _sha(args.engine / 'libneug.so')}
    _save(root / 'aligned/problem.json', aligned)
    _save(root / 'aligned/report.json', report)
    print(json.dumps({k: report[k] for k in ('plans_before', 'plans_after', 'catalogs', 'reasons')}))


if __name__ == '__main__':
    main()
