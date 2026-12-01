"""Development validation of selections made independently of the rewriter.

This adapter never generates, selects, reprices, or extends a selection model.
Its prepare stage is read-only apart from audit/input artifacts. Validation
compiles original queries against selected catalogs; measurement builds owned
clones and obtains fresh samples through the existing common runtime protocol.
"""
import argparse
from fractions import Fraction
from pathlib import Path
import os

import yaml

from . import hetionet_implicit_campaign as campaign
from .check_automatic_rewrites import candidate_catalog
from .count_graph_semantics import build_count_catalog
from .hetionet_cost_choice_experiment import (Experiment as CatalogValidation,
    model_cost, read, reuse_materialization, runtime_cost_audit)
from .hetionet_rewrite_rerun import clone_checked, compare_signatures
from .select import METHODS, digest, save
from .runtime_statistics_policy import source_policy, verify_policy
from .verify_bound_count_semantics import Verifier, original_scope_graph
from myscripts.index_runtime_batches import IMPLICIT_INDEX_REWRITE_POLICY
from myscripts.index_execution_work_model import validated_work
from myscripts.measure_index_runtime import EngineGuard, StorageBudgetExceeded


BUDGETS = [0, 2000000, 8000000, 32000000, 128000000]


def compare_model(problem, observations):
    """Classify differences without copying any observed price into the model."""
    queries = {query['id']: query for query in problem['queries']}
    rows = []
    for (selected, qid), actual in sorted(observations.items()):
        query = queries[qid]
        predicted = model_cost(query, selected)
        value = Fraction(str(actual['cost']))
        status = ('baseline_cost_changed' if Fraction(str(actual['baseline_cost'])) != Fraction(str(query['baseline_cost']))
                  else 'implicit_more_expensive' if value > predicted
                  else 'implicit_cheaper' if value < predicted else 'equal')
        rows.append(dict(selected=list(selected), query_id=qid, generated_model_cost=str(predicted),
            implicit_cost=str(value), delta=str(value - predicted), status=status,
            generated_minimum_plan_ids=[p['id'] for p in query['plans']
                if set(p['requires']) <= set(selected) and Fraction(str(p['cost'])) == predicted],
            implicit_used_candidates=actual['used_candidates'], semantic_status=actual['semantic_status'],
            evidence=actual['evidence'], index_rewrite_search=actual.get('index_rewrite_search')))
    return dict(status='passed' if all(row['status'] == 'equal' for row in rows) else 'cost_differences_require_diagnosis',
        semantic_status='passed', checked_query_catalogs=len(rows),
        equal_costs=sum(row['status'] == 'equal' for row in rows), rows=rows,
        selection_model_modified=False, selections_modified=False,
        rewrite_costs_used_for_selection=False, runtime_measurements_used_for_selection=False)


def runtime_implicit_comparison(observations, selected, measured):
    """Keep direct-model prediction error separate from metadata/runtime error."""
    rows = []
    selected = tuple(sorted(selected))
    for qid, actual in measured['queries'].items():
        model_qid = actual['model_query_id']
        expected = observations[(selected, model_qid)]['cost']
        work = validated_work(actual['execution_cost'], actual['logical_plan_stage'])
        rows.append(dict(query_id=qid, model_query_id=model_qid,
            implicit_metadata_cost=expected, opened_database_cost=work, delta=work - expected,
            status='equal' if work == expected else 'statistics_or_execution_plan_difference'))
    return dict(all_costs_equal=all(row['status'] == 'equal' for row in rows), rows=rows,
                model_modified=False, selections_modified=False)


class Experiment(CatalogValidation):
    def __init__(self, args):
        # Deliberately do not call the legacy constructor: it owns production
        # repricing/closure, which this independent-selection workflow forbids.
        self.args, self.root = args, args.output.resolve()
        self.source, self.selection_root = args.source.resolve(), args.selection_root.resolve()
        self.catalog_source = (args.catalog_source or args.source).resolve()
        self.library = args.engine.resolve()
        self.probe = self.library / 'check_index_rewrites'
        self.runner = self.library / 'benchmark_index_queries'
        self.schema = self.catalog_source / 'catalog/schema.yaml'
        self.statistics = args.statistics.resolve()
        self.statistics_policy = source_policy(self.catalog_source)
        os.environ['LD_LIBRARY_PATH'] = str(self.library)
        self.env = {**os.environ, 'NEUG_DISABLE_INDEX_REWRITE': '0'}
        self.env.pop('NEUG_INDEX_REWRITE_ALLOW_TARGETS', None)
        self.guard, self.runtime_guard = EngineGuard(self.probe), EngineGuard(self.runner)
        if any(self.library / 'libneug.so' not in guard.paths for guard in (self.guard, self.runtime_guard)):
            raise ValueError('Validation and runtime must load the same frozen library')
        self.problem_path = (args.problem or self.selection_root / 'estimated/problem.json').resolve()
        self.summary_path = (args.summary or self.selection_root / 'selection-rounds/0/summary.json').resolve()
        self.problem, self.summary = read(self.problem_path), read(self.summary_path)
        self.enumeration = read(self.catalog_source / 'plans/native-enumeration.json')
        self.builds = read(self.catalog_source / 'plans/native-builds.json')
        self.workload = read(self.source / 'workload.json')
        self.queries = {q['id']: q for q in self.enumeration['input']['queries']}
        if len(self.queries) != 26 or sum(q['count'] for q in self.workload) != 100000:
            raise ValueError('Expected the original Hetionet 26-query, 100,000-request workload')
        if {(r['budget_bytes'], r['method']) for r in self.summary} != {(b, m) for b in BUDGETS for m in METHODS.values()}:
            raise ValueError('All four methods and five budgets must be selected before validation')
        self.decisions = []
        for row in self.summary:
            path = Path(row['decision']) if 'decision' in row else self.summary_path.parent / 'selections' / str(row['budget_bytes']) / row['method'] / 'deployment-selection.json'
            decision = read(path)
            if (row.get('selection_status') != 'completed' or decision['selected'] != row['selected']
                    or Fraction(str(decision['size_bytes'])) > row['budget_bytes']):
                raise ValueError('Invalid or infeasible independently selected deployment')
            self.decisions.append(path.resolve())
        counts = {q['model_query_id']: Fraction(q['count'], 100000) for q in self.workload}
        if counts != {q['id']: Fraction(str(q['frequency'])) for q in self.problem['queries']}:
            raise ValueError('Selection and runtime frequencies differ')
        if any(q['cypher'] != self.queries[q['model_query_id']]['cypher'] for q in self.workload):
            raise ValueError('Runtime must use the same original query texts')
        schema = yaml.safe_load((self.catalog_source / 'prepare/schema.yaml').read_text())
        self.verifier = Verifier(build_count_catalog(self.enumeration, self.builds), schema)
        self.original_graphs = {qid: self.verifier.canonical_graph(original_scope_graph(self.enumeration, qid)) for qid in self.queries}
        self.definitions = {}
        for candidate in self.enumeration['candidates']:
            cid = candidate['id']
            _, definition = candidate_catalog(schema, candidate, self.builds[cid])
            self.definitions[cid] = {**definition, 'id': cid}
        inputs = [self.problem_path, self.summary_path, *self.decisions, self.statistics,
            self.source / 'experiment.json', self.source / 'workload.json', self.source / 'baseline/validated.json',
            self.source / 'prepare/base-db-snapshot.json', self.catalog_source / 'plans/native-enumeration.json',
            self.catalog_source / 'plans/native-builds.json', self.catalog_source / 'prepare/schema.yaml', self.catalog_source / 'prepare/statistics.json', self.schema,
            self.library / 'snapshot.json']
        code = [Path(__file__)] + [Path(__file__).with_name(name + '.py') for name in (
            'hetionet_cost_choice_experiment', 'hetionet_implicit_campaign', 'hetionet_rewrite_rerun',
            'verify_bound_count_semantics', 'count_graph_semantics', 'indexed', 'materialization_provenance',
            'runtime_statistics_policy')]
        code += [Path(__file__).resolve().parents[1] / 'myscripts' / (name + '.py') for name in (
            'measure_index_runtime', 'index_runtime_batches', 'index_execution_work_model', 'statistics_collection_options')]
        self.manifest = dict(version='hetionet-independent-selection-development-validation-v1',
            selection_root=str(self.selection_root), source=str(self.source), catalog_source=str(self.catalog_source),
            runtime_statistics_policy=self.statistics_policy,
            source_sha256={str(p): campaign.file_hash(p) for p in inputs},
            implementation_sha256={str(p): campaign.file_hash(p) for p in code},
            compiler_engine_digest=self.guard.digest, runtime_engine_digest=self.runtime_guard.digest,
            timeout_seconds=args.timeout, query_timeout_seconds=args.query_timeout,
            build_timeout_seconds=args.build_timeout, runtime_input='original_query_and_registered_index_catalog_only',
            warmup=1, timed_samples=5, weighted_request_count=100000,
            modifies_selection_model=False, modifies_selections=False, reuses_historical_timings=False)
        campaign.immutable(self.root / 'manifest.json', self.manifest)
        campaign.immutable(self.root / 'workload.json', self.workload)
        self.verify_inputs()

    def verify_inputs(self):
        for guard in (self.guard, self.runtime_guard):
            guard.verify(full=True)
        for key in ('source_sha256', 'implementation_sha256'):
            for path, expected in self.manifest[key].items():
                if campaign.file_hash(path) != expected:
                    raise ValueError('Validation evidence changed: ' + path)

    def prepare(self):
        selected_sets = {tuple(sorted(row['selected'])) for row in self.summary}
        for selected in selected_sets:
            folder = self.root / 'prepared-inputs' / digest(selected)[:24]
            campaign.immutable(folder / 'input.json', dict(stats_path=str(self.statistics),
                candidates=[self.definitions[cid] for cid in selected],
                queries=[{key: query[key] for key in ('id', 'cypher', 'parameter_types') if key in query}
                         for query in self.queries.values()]))
        save(self.root / 'preparation-complete.json', dict(status='passed', unique_catalogs=len(selected_sets),
            query_catalogs=len(selected_sets) * len(self.queries), method_budget_cases=20,
            compiler_invocations=0, database_opens=0, modified_selection_model=False))

    def validate(self):
        groups = {tuple(sorted(row['selected'])): set(self.queries) for row in self.summary}
        observations = self.catalogs(groups, 'selected-plans')
        audit = compare_model(self.problem, observations)
        save(self.root / 'production-alignment.json', audit)
        save(self.root / 'validation-complete.json', dict(status=audit['status'], semantic_status='passed',
            query_catalogs=len(observations), unique_catalogs=len(groups), method_budget_cases=20,
            model_modified=False, selections_modified=False,
            audit_sha256=campaign.file_hash(self.root / 'production-alignment.json')))

    def measure(self):
        validation = read(self.root / 'validation-complete.json')
        if (validation.get('semantic_status') != 'passed' or validation.get('model_modified') is not False
                or validation['audit_sha256'] != campaign.file_hash(self.root / 'production-alignment.json')):
            raise ValueError('All selected production rewrites require unchanged-model semantic validation')
        # Re-read only hash-checked compiler checkpoints; do not call reprice or
        # selection. A remaining estimate discrepancy stays visible in audits.
        observations = self.catalogs({tuple(sorted(row['selected'])): set(self.queries) for row in self.summary}, 'selected-plans')
        source_cfg = read(self.source / 'experiment.json')
        cfg = {**source_cfg, 'runner': str(self.runner), 'engine_digest': self.runtime_guard.digest,
            'runs': 5, 'warmup': 1, 'query_timeout_seconds': self.args.query_timeout,
            'build_timeout_seconds': self.args.build_timeout, 'rewrite_policy': IMPLICIT_INDEX_REWRITE_POLICY,
            'selection_model': 'independently_priced_generated_complete_plans',
            'validation_manifest_sha256': campaign.file_hash(self.root / 'manifest.json'),
            'timing_samples_reused': False, 'runtime_costs_used_to_reselect': False,
            'runtime_statistics_policy': self.statistics_policy,
            'statistics_collection_limits': verify_policy(self.statistics_policy)}
        campaign.immutable(self.root / 'experiment.json', cfg)
        base = self.root / 'baseline/database'
        clone_checked(self.source / 'prepare/base-db', base, read(self.source / 'prepare/base-db-snapshot.json'))
        baseline = campaign.measure(cfg, base, self.root / 'baseline', self.workload, self.runtime_guard, {})
        oracle = read(self.source / 'baseline/validated.json')
        compare_signatures(baseline, oracle)
        measured, rows = {}, []
        direct_audits = {'no-index': runtime_cost_audit(self.problem, [], baseline)}
        implicit_audits = {'no-index': runtime_implicit_comparison(observations, [], baseline)}
        for item in sorted(self.summary, key=lambda r: (r['budget_bytes'], r['method'])):
            selected, budget = sorted(item['selected']), item['budget_bytes']
            cid = digest(selected)[:20] if selected else 'no-index'
            if selected and cid not in measured:
                folder = self.root / 'configurations' / cid
                try:
                    reused = reuse_materialization(self.source, selected, folder, budget, self.builds,
                        self.runtime_guard.digest, prior_roots=self.args.reuse_materializations) if self.args.reuse_materializations else None
                    database, deployment = reused or campaign.deploy(cfg, base, self.builds, selected, folder, budget, self.runtime_guard)
                except StorageBudgetExceeded as error:
                    raise ValueError('Actual storage exceeds budget; retained evidence requires a uniform storage-model fix') from error
                result = campaign.measure(cfg, database, folder / 'measurements', self.workload, self.runtime_guard,
                    campaign.targets(self.builds, selected), baseline=baseline)
                compare_signatures(result, oracle)
                measured[cid] = result, deployment
                direct_audits[cid] = runtime_cost_audit(self.problem, selected, result)
                implicit_audits[cid] = runtime_implicit_comparison(observations, selected, result)
            result, deployment = measured[cid] if selected else (baseline, {'storage_bytes': 0, 'build_wall_seconds': 0})
            if deployment['storage_bytes'] > budget:
                raise ValueError('Shared materialization exceeds the current budget')
            rows.append({**item, 'status': 'passed', 'selected_count': len(selected),
                'configuration_id': cid, 'configuration_path': str(self.root / 'configurations' / cid if selected else self.root / 'baseline'),
                'estimated_storage_bytes': float(Fraction(str(item['storage_bytes']))),
                'actual_storage_bytes': deployment['storage_bytes'], 'weighted_total_seconds': result['weighted_total_ms'] / 1000,
                'weighted_average_ms': result['weighted_total_ms'] / 100000,
                'speedup': baseline['weighted_total_ms'] / result['weighted_total_ms'],
                'queries_with_selected_target_in_plan': result['queries_with_selected_target_in_plan'],
                'validated_queries': result['validated_queries'], 'model_gain_ratio_to_opt': item['gain_ratio_to_complete_plan_optimum'],
                'model_complete_plan_cost': item['complete_plan_cost'], 'build_wall_seconds': deployment['build_wall_seconds']})
            campaign.report(self.root, cfg, rows, baseline)
            save(self.root / 'runtime-model-cost-audit.json', dict(generated_model_vs_runtime=direct_audits,
                implicit_metadata_vs_runtime=implicit_audits, runtime_costs_used_to_reselect=False))
        self.verify_inputs()
        unique = [baseline] + [value[0] for value in measured.values()]
        save(self.root / 'measurement-complete.json', dict(status='passed_correct_query_measurements',
            method_budget_cases=len(rows), validated_query_cases=sum(row['validated_queries'] for row in rows),
            unique_catalogs=len(unique), executed_samples=sum(len(q['samples']) for r in unique for q in r['queries'].values()),
            all_typed_results_match_baseline=True, all_actual_storage_within_budget=True,
            all_opened_database_scores_equal_implicit_metadata=all(a['all_costs_equal'] for a in implicit_audits.values()),
            all_opened_database_scores_equal_generated_model=all(a['all_costs_equal'] for a in direct_audits.values()),
            runtime_costs_used_to_reselect=False, historical_timing_samples_reused=False,
            evidence_sha256={str(p): campaign.file_hash(p) for p in (
                self.root / 'results.json', self.root / 'runtime-model-cost-audit.json', self.root / 'production-alignment.json')}))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('selection-root', 'source', 'engine', 'statistics', 'output'):
        parser.add_argument('--' + name, type=Path, required=True)
    for name in ('problem', 'summary', 'catalog-source'):
        parser.add_argument('--' + name, type=Path)
    parser.add_argument('--workers', type=int, default=4)
    parser.add_argument('--timeout', type=int, default=900)
    parser.add_argument('--query-timeout', type=int, default=1800)
    parser.add_argument('--build-timeout', type=int, default=1800)
    parser.add_argument('--reuse-materializations', type=Path, action='append', default=[])
    parser.add_argument('--stage', choices=('prepare', 'validate', 'measure'), default='prepare')
    args = parser.parse_args(argv)
    if min(args.workers, args.timeout, args.query_timeout, args.build_timeout) <= 0:
        parser.error('Worker counts and deadlines must be positive')
    getattr(Experiment(args), args.stage)()


if __name__ == '__main__':
    main()
