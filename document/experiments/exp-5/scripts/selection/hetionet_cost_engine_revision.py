"""Reprice original Hetionet plans with a new engine and inherited storage prices.

Only candidate size_bytes are inherited from the previous certified selection.
Every query cost and additional production witness is compiled by the new
engine. Physical indexes may be cloned, but all timing samples are fresh.
"""
import argparse
import copy
from collections import defaultdict
from fractions import Fraction
from pathlib import Path

from . import hetionet_implicit_campaign as campaign
from .hetionet_cost_choice_experiment import Experiment, read, revised_problem
from .select import digest, save


VERSION = 'hetionet-engine-revision-with-inherited-storage-v1'


def verify_hashes(hashes):
    for name, expected in hashes.items():
        if campaign.file_hash(name) != expected:
            raise ValueError('Engine revision input changed: ' + name)


def inherit_candidate_storage(original, previous, builds):
    """Copy only storage prices; retain original plans, costs and provenance."""
    original_candidates = {c['id']: c for c in original['candidates']}
    previous_candidates = {c['id']: c for c in previous['candidates']}
    if (len(original_candidates) != len(original['candidates'])
            or len(previous_candidates) != len(previous['candidates'])
            or set(original_candidates) != set(previous_candidates)
            or set(original_candidates) != set(builds)):
        raise ValueError('Original, previous and native-build candidate identities differ')
    result = copy.deepcopy(original)
    for candidate in result['candidates']:
        prior = previous_candidates[candidate['id']]
        if ({k: v for k, v in candidate.items() if k != 'size_bytes'} !=
                {k: v for k, v in prior.items() if k != 'size_bytes'}):
            raise ValueError('Previous candidate changed fields other than storage: ' + candidate['id'])
        price = Fraction(str(prior['size_bytes']))
        if price <= 0 or price.denominator != 1:
            raise ValueError('Inherited storage price must be positive integer bytes')
        candidate['size_bytes'] = prior['size_bytes']
    return result


def validate_previous(source, previous):
    """Validate the previous final storage model against original definitions."""
    source, previous = Path(source).resolve(), Path(previous).resolve()
    hashes = {}

    def checked(path):
        path = Path(path).resolve()
        hashes[str(path)] = campaign.file_hash(path)
        return read(path)

    manifest = checked(previous / 'manifest.json')
    if Path(manifest['source']).resolve() != source:
        raise ValueError('Previous storage prices refer to another source campaign')
    final = checked(previous / 'final-selection.json')
    if (final.get('status') != 'passed'
            or final.get('all_selected_query_scores_equal_model_costs') is not True
            or final.get('method_budget_cases') != 20):
        raise ValueError('Previous selection lacks a complete production/model closure')
    problem_path = Path(final['problem']).resolve()
    if previous not in problem_path.parents:
        raise ValueError('Previous final problem is outside its campaign')
    problem = checked(problem_path)
    if digest(problem) != final.get('problem_sha256'):
        raise ValueError('Previous final problem hash differs')
    alignment = checked(final['production_alignment'])
    if alignment.get('status') != 'passed' or alignment.get('regressions'):
        raise ValueError('Previous production/model alignment did not pass')
    revision = checked(previous / 'storage-revision.json')
    if (revision.get('status') != 'passed'
            or revision.get('queries_and_plan_costs_unchanged') is not True
            or revision.get('latencies_used_for_selection') is not False):
        raise ValueError('Previous storage revision is not independently recorded')
    verify_hashes(revision['files_sha256'])
    hashes.update(revision['files_sha256'])
    storage_problem = checked(previous / 'estimated/problem.json')
    if (digest(storage_problem) != revision.get('revised_problem_sha256')
            or problem['candidates'] != storage_problem['candidates']):
        raise ValueError('Previous final storage differs from the recorded storage revision')
    prices = revision.get('candidate_prices', {})
    if (set(prices) != {c['id'] for c in problem['candidates']}
            or any(prices[c['id']].get('revised_size_bytes') != c['size_bytes']
                   for c in problem['candidates'])):
        raise ValueError('Previous candidate prices lack matching revision evidence')
    for relative in ('plans/native-enumeration.json', 'plans/native-builds.json',
                     'plans/prepared.json', 'metadata-reserve/problem.json', 'workload.json',
                     'prepare/schema.yaml', 'prepare/statistics.json',
                     'catalog/schema.yaml', 'catalog/statistics.json'):
        path = source / relative
        hashes[str(path)] = campaign.file_hash(path)
        if manifest['source_sha256'].get(str(path)) != hashes[str(path)]:
            raise ValueError('Previous native definitions/source identity differs: ' + relative)
    original = read(source / 'metadata-reserve/problem.json')
    builds = read(source / 'plans/native-builds.json')
    inherited = inherit_candidate_storage(original, problem, builds)
    verify_hashes(hashes)
    return inherited, {'previous_root': str(previous), 'previous_final_selection': str(previous / 'final-selection.json'),
        'previous_final_problem': str(problem_path), 'previous_final_problem_sha256': digest(problem),
        'previous_storage_revision': str(previous / 'storage-revision.json'),
        'original_problem': str(source / 'metadata-reserve/problem.json'),
        'original_problem_sha256': digest(original), 'original_queries_sha256': digest(original['queries']),
        'original_plan_count': sum(len(q['plans']) for q in original['queries']),
        'previous_plan_count': sum(len(q['plans']) for q in problem['queries']),
        'inherited_candidate_storage': {c['id']: c['size_bytes'] for c in problem['candidates']},
        'only_candidate_storage_inherited': True, 'previous_plan_costs_inherited': False,
        'previous_timing_samples_reused': False, 'files_sha256': hashes}


def priced_problem(original_with_inherited_sizes, prices, baseline, revision_path, manifest_path):
    result = revised_problem(original_with_inherited_sizes, prices, baseline)
    result['model_provenance'].update(
        storage='previous_certified_storage_revision_candidate_prices',
        storage_revision=str(Path(revision_path).resolve()),
        engine_revision_version=VERSION,
        previous_plan_costs_inherited=False,
        previous_timing_samples_reused=False,
        manifest_sha256=campaign.file_hash(manifest_path))
    return result


class EngineRevision(Experiment):
    def __init__(self, args):
        previous, root = args.previous.resolve(), args.root.resolve()
        if previous == root or previous in root.parents or root in previous.parents:
            raise ValueError('New engine campaign must be separate from the previous campaign')
        inherited, provenance = validate_previous(args.source, previous)
        super().__init__(args)
        # super validates the original candidate/plan/build pool before prices
        # are replaced. No previous query, plan or cost object enters self.old.
        if self.old['queries'] != inherited['queries']:
            raise AssertionError('Original plan pool changed during initialization')
        self.old = inherited
        self.previous = previous
        code = Path(__file__).resolve()
        test = code.parent / 'tests/test_hetionet_cost_engine_revision.py'
        archives = {}
        for path in (code, test):
            relative = path.relative_to(code.parent)
            archive = self.root / 'validation/source-archive/selection' / relative
            archive.parent.mkdir(parents=True, exist_ok=True)
            data = path.read_bytes()
            if archive.exists() and archive.read_bytes() != data:
                raise ValueError('Archived engine-revision implementation changed')
            if not archive.exists():
                archive.write_bytes(data)
            expected = campaign.file_hash(path)
            provenance['files_sha256'][str(path)] = expected
            provenance['files_sha256'][str(archive)] = expected
            archives[str(path)] = str(archive)
        self.revision = {'version': VERSION, 'status': 'passed', **provenance,
            'engine_digest': self.guard.digest, 'probe': str(self.probe), 'library': str(self.library),
            'source_archives': archives, 'query_costs': 'all_original_plan_catalogs_recompiled_with_current_engine',
            'physical_materialization_reuse_only': True,
            'measurement_policy': 'fresh_baseline_and_all_selected_catalog_timings_with_current_engine'}
        campaign.immutable(self.root / 'engine-revision.json', self.revision)
        self.verify_inputs()

    def verify_inputs(self):
        super().verify_inputs()
        if hasattr(self, 'revision'):
            verify_hashes(self.revision['files_sha256'])

    def reprice(self):
        self.verify_inputs()
        groups = defaultdict(set)
        for query in self.old['queries']:
            for plan in query['plans']:
                groups[tuple(sorted(set(plan['requires'])))].add(query['id'])
        if sum(len(q['plans']) for q in self.old['queries']) != 2769:
            raise ValueError('New engine must reprice the original 2,769-plan pool')
        groups[()] = set(self.queries)
        prices = self.catalogs(groups, 'pricing')
        baseline = {qid: prices[((), qid)] for qid in self.queries}
        for (selected, qid), observed in prices.items():
            if observed['baseline_cost'] != baseline[qid]['cost']:
                raise ValueError('Baseline score depends on the registered candidate catalog: ' + qid)
        problem = priced_problem(self.old, prices, baseline,
            self.root / 'engine-revision.json', self.root / 'manifest.json')
        campaign.immutable(self.root / 'estimated/problem.json', problem)
        campaign.immutable(self.root / 'workload.json', self.workload)
        save(self.root / 'reprice-complete.json', {'status': 'passed', 'catalog_count': len(groups),
            'query_catalog_count': len(prices), 'original_plan_count': 2769,
            'semantic_proofs_passed': len(prices), 'problem_sha256': digest(problem),
            'engine_revision': str(self.root / 'engine-revision.json'),
            'candidate_storage_inherited_from_previous_final': True,
            'previous_plan_costs_inherited': False, 'previous_timing_samples_reused': False,
            'executes_queries': False, 'executes_fills': False})
        self.verify_inputs()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('source', 'root', 'previous', 'probe', 'library', 'base-statistics'):
        parser.add_argument('--' + name, type=Path, required=True)
    parser.add_argument('--runner', type=Path)
    parser.add_argument('--reuse-materializations', type=Path, action='append', default=[])
    parser.add_argument('--stage', choices=['reprice', 'select', 'measure', 'all'], default='reprice')
    parser.add_argument('--workers', type=int, default=4)
    parser.add_argument('--timeout', type=int, default=180)
    parser.add_argument('--exact-timeout', type=int, default=3600)
    parser.add_argument('--max-rounds', type=int, default=10)
    args = parser.parse_args(argv)
    if min(args.workers, args.timeout, args.exact_timeout, args.max_rounds) <= 0:
        parser.error('Worker counts, timeouts and refinement rounds must be positive')
    if args.stage in ('measure', 'all') and args.runner is None:
        parser.error('Measurement requires --runner')
    experiment = EngineRevision(args)
    if args.stage in ('reprice', 'all'):
        experiment.reprice()
    if args.stage in ('select', 'all'):
        experiment.select()
    if args.stage in ('measure', 'all'):
        experiment.measure()


if __name__ == '__main__':
    main()
