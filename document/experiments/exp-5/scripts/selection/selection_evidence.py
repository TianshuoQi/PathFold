"""Resolve original price evidence separately from a revised selector's output.

No generation, pricing, solving or database operation occurs here. A revision
uses the complete original model bytes and records a new selector identity;
the original successful generation/pricing attempts are never recreated.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re


VERSION = 'completed_model_selector_revision_v1'
REVISION_FILE = 'selection-revision.json'
SELECTOR_MODULES = ('selection/optimizer.py', 'selection/select.py',
                    'selection/exact.py', 'selection/ranked_baselines.py')
PARENT_FILES = ('experiment-manifest.json', 'generation-complete.json',
                'estimate-complete.json', 'estimated/manifest.json',
                'estimated/problem.json', 'estimated/completed-preparation.json',
                'estimated/costs.json', 'selections/selection-session.json')
DECLARATIONS = {
    'reuses_complete_parent_model': True,
    'new_metadata_preparations': 0,
    'new_query_prices': 0,
    'uses_runtime_measurements': False,
    'changes_candidate_pool': False,
    'changes_model_bytes': False,
    'changes_budget_or_search_limits': False,
}


def _require(value, message):
    if not value:
        raise ValueError(message)


def _object(pairs):
    result = {}
    for key, value in pairs:
        _require(key not in result, 'Duplicate key in selection evidence: ' + key)
        result[key] = value
    return result


def _invalid(value):
    raise ValueError('Non-finite value in selection evidence: ' + value)


def _read(path):
    return json.loads(Path(path).read_bytes(), object_pairs_hook=_object,
                      parse_constant=_invalid)


def _sha(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _absolute(value, description):
    _require(isinstance(value, str) and Path(value).is_absolute(),
             description + ' must be an absolute path')
    path = Path(value).resolve()
    _require(str(path) == value, description + ' must use its canonical path')
    return path


def _zero(value):
    return type(value) is int and value == 0


def _hash(value):
    return isinstance(value, str) and re.fullmatch('[0-9a-f]{64}', value) is not None


def _archive(snapshot_path, manifest_path, estimate_path, manifest, verify_file, evidence):
    snapshot = _read(snapshot_path)
    _require(snapshot.get('version') == 'archived_completed_pricing_implementation_v1'
             and snapshot.get('status') == 'passed'
             and snapshot.get('archived_after_completed_pricing') is True
             and snapshot.get('all_original_files_match_completed_manifest') is True,
             'Original implementation snapshot is incomplete')
    for key, path in (('manifest', manifest_path), ('estimate_complete', estimate_path)):
        _require(snapshot.get('origin_' + key) == str(path)
                 and snapshot.get('origin_' + key + '_sha256') == evidence[str(path)],
                 'Original implementation snapshot belongs to another ' + key)
    originals = manifest.get('implementation_sha256')
    _require(isinstance(originals, dict) and originals,
             'Parent manifest omits original implementation identities')
    files = snapshot.get('files')
    _require(isinstance(files, list) and files, 'Original implementation snapshot has no files')
    observed, destinations = {}, set()
    for row in files:
        _require(isinstance(row, dict), 'Malformed archived implementation row')
        original = _absolute(row.get('original_path'), 'Original implementation')
        relative = row.get('relative_path')
        _require(isinstance(relative, str) and relative and not Path(relative).is_absolute()
                 and '..' not in Path(relative).parts
                 and original.as_posix().endswith('/' + relative),
                 'Invalid archived implementation relative path')
        archived = _absolute(row.get('snapshot_path'), 'Archived implementation')
        _require(archived == (snapshot_path.parent / relative).resolve()
                 and str(original) not in observed and str(archived) not in destinations,
                 'Duplicate or misplaced archived implementation')
        observed[str(original)] = row.get('sha256')
        destinations.add(str(archived))
        verify_file(archived, row.get('sha256'), 'Archived implementation')
    _require(observed == originals, 'Archived implementation map differs from parent manifest')
    # The historical original paths may now contain a later legitimate source
    # revision. Only the archived bytes are required to match their old hashes.


def _parameters(parameters, manifest):
    _require(isinstance(parameters, dict), 'Missing original selection parameters')
    budgets = parameters.get('budgets')
    _require(isinstance(budgets, list) and budgets
             and all(type(value) is int and value >= 0 for value in budgets)
             and budgets == sorted(set(budgets))
             and _digest(budgets) == _digest(manifest.get('budgets_bytes')),
             'Selection budget domain differs from original manifest')
    methods = parameters.get('methods')
    _require(isinstance(methods, list) and all(isinstance(name, str) for name in methods)
             and methods == sorted(set(methods))
             and isinstance(manifest.get('methods'), dict)
             and set(methods) == set(manifest['methods']),
             'Selection method domain differs from original manifest')
    for name in ('workers', 'max_heuristic_evaluations'):
        _require(type(parameters.get(name)) is int and parameters[name] > 0,
                 'Invalid original selection limit: ' + name)
    _require(parameters.get('universe_mapping') == 'exact'
             and parameters.get('model') == 'query_rewrite_cost'
             and _zero(parameters.get('branch_and_bound_nodes'))
             and _hash(parameters.get('problem_sha256'))
             and _hash(parameters.get('enumeration_sha256')),
             'Original selection session has another model or universe contract')
    from fractions import Fraction
    try:
        original_limit = Fraction(str(manifest['exact_timeout_seconds']))
        actual_limit = Fraction(str(parameters['time_limit']))
    except (KeyError, ValueError, ZeroDivisionError) as error:
        raise ValueError('Invalid original exact time limit') from error
    _require(original_limit == actual_limit and actual_limit > 0,
             'Exact time limit differs from original manifest')


def resolve_selection_evidence(selection_root, *, require_selection_complete=False):
    """Return decision paths and independently pinned original model paths.

    Legacy runs keep their existing validation in their consumer. A revision
    must prove successful original pricing and preserve the exact old session
    parameters, regardless of whether the old selector finished. All returned
    ``evidence_sha256`` entries can be pinned in a runtime attachment or audit.
    """
    decision_root = Path(selection_root).resolve()
    revision_path = decision_root / REVISION_FILE
    completion_path = decision_root / 'selection-complete.json'
    if not revision_path.exists():
        if completion_path.exists():
            _require('selection_revision_sha256' not in _read(completion_path),
                     'Selection completion lost its revision manifest')
        manifest = _read(decision_root / 'experiment-manifest.json')
        enumeration = decision_root / 'source/plans' / (
            'selection-enumeration.json' if manifest.get('complete_plan_candidate_gate')
            else 'native-enumeration.json')
        problem_path = decision_root / 'estimated/problem.json'
        evidence = {}
        if (completion_path.exists() and _read(completion_path).get('problem_alignment') ==
                'production_automatic_rewrite_reproduced_plans_only'):
            # Plans the frozen production rewriter does not reproduce were
            # removed from the unchanged estimated model; nothing was repriced.
            align_path = decision_root / 'align-complete.json'
            aligned = _read(align_path)
            _require(aligned.get('status') == 'passed' and
                     aligned.get('estimated_problem_sha256') == _sha(problem_path),
                     'Aligned problem must derive from the unchanged estimated model')
            problem_path = decision_root / 'aligned/problem.json'
            _require(aligned.get('problem_sha256') == _sha(problem_path), 'Aligned problem changed')
            evidence = {str(align_path): _sha(align_path),
                        str(decision_root / 'aligned/report.json'): _sha(decision_root / 'aligned/report.json')}
        return dict(decision_root=decision_root, evidence_root=decision_root,
                    source_root=decision_root / 'source',
                    problem_path=problem_path,
                    enumeration_path=enumeration, parent_manifest=manifest,
                    revision=None, evidence_sha256=evidence)

    revision = _read(revision_path)
    _require(isinstance(revision, dict) and revision.get('version') == VERSION
             and revision.get('stage') == 'selection_only', 'Unsupported selection revision protocol')
    evidence_root = _absolute(revision.get('parent_root'), 'Parent evidence root')
    _require(evidence_root != decision_root and evidence_root not in decision_root.parents
             and decision_root not in evidence_root.parents,
             'Selection revision output must be separate from its parent evidence')
    _require(not (evidence_root / REVISION_FILE).exists(),
             'Selection revision must anchor original independent pricing, not another revision')
    declared = revision.get('declarations')
    _require(isinstance(declared, dict) and set(declared) == set(DECLARATIONS)
             and all(type(declared[key]) is type(expected) and declared[key] == expected
                     for key, expected in DECLARATIONS.items()),
             'Selection revision declarations must preserve the complete original model')
    evidence = {str(revision_path): _sha(revision_path)}

    def verify_file(path, expected, description):
        path = Path(path)
        _require(_hash(expected) and path.is_file(), description + ' is missing or malformed: ' + str(path))
        actual = evidence.get(str(path))
        if actual is None:
            actual = _sha(path)
            evidence[str(path)] = actual
        _require(actual == expected, description + ' changed: ' + str(path))

    def pins(mapping, description):
        _require(isinstance(mapping, dict) and mapping, 'Missing ' + description)
        for name, expected in mapping.items():
            verify_file(_absolute(name, description), expected, description)

    parent_pins = revision.get('parent_evidence_sha256')
    required = {str(evidence_root / name) for name in PARENT_FILES}
    archive_path = _absolute(revision.get('parent_implementation_snapshot'), 'Parent implementation snapshot')
    required.add(str(archive_path))
    attempts = revision.get('parent_stage_attempts')
    _require(isinstance(attempts, dict) and set(attempts) == {'generate', 'estimate'},
             'Original successful generate and estimate attempts are required')
    for value in attempts.values():
        required.add(str(_absolute(value, 'Original phase attempt')))
    _require(isinstance(parent_pins, dict) and required <= set(parent_pins),
             'Revision omits required original complete pricing evidence')
    pins(parent_pins, 'Parent evidence')
    manifest_path = evidence_root / 'experiment-manifest.json'
    estimate_path = evidence_root / 'estimate-complete.json'
    manifest = _read(manifest_path)
    generation = _read(evidence_root / 'generation-complete.json')
    estimate = _read(estimate_path)
    _require(generation.get('status') == 'generated_pending_independent_pricing'
             and estimate.get('status') == 'passed', 'Parent generation or independent pricing is incomplete')
    _require(type(estimate.get('priced_jobs')) is int and estimate['priced_jobs'] > 0,
             'Parent has no complete independent prices')
    _require(all(_zero(estimate.get(key)) for key in
                 ('implicit_rewrite_searches', 'query_executions', 'physical_builds')),
             'Parent prices were not completed without query or FILL execution')
    _require(manifest.get('runtime_measurements_used_for_selection') is False
             and manifest.get('implicit_rewriter_used_for_selection') is False
             and _hash(manifest.get('engine_snapshot_sha256')),
             'Parent model lacks independent pricing provenance')
    _require(estimate.get('problem_sha256') == evidence[str(evidence_root / 'estimated/problem.json')]
             and estimate.get('completed_preparation_sha256') ==
                 evidence[str(evidence_root / 'estimated/completed-preparation.json')],
             'Parent complete pricing model or preparation hash differs')
    pins(manifest.get('input_sha256'), 'Parent input')
    pins(generation.get('artifact_sha256'), 'Original generation artifact')
    _archive(archive_path, manifest_path, estimate_path, manifest, verify_file, evidence)
    pricing = _read(evidence_root / 'estimated/manifest.json')
    _require(pricing.get('catalog_source_metadata_only') is True
             and pricing.get('executes_database_queries') is False
             and pricing.get('query_timings_used') is False
             and pricing.get('rewrite_costs_used') is False
             and _zero(pricing.get('implicit_rewrite_searches')),
             'Parent independent pricing manifest is incomplete or uses runtime prices')
    pins(pricing.get('input_sha256'), 'Original pricing input')
    # The old pricing implementation is checked through its archive, not by
    # demanding that historical working-tree paths still contain old code.
    pricing_implementation = pricing.get('implementation_sha256')
    _require(isinstance(pricing_implementation, dict) and pricing_implementation,
             'Parent pricing omits implementation identity')
    for name, expected in pricing_implementation.items():
        _require(manifest['implementation_sha256'].get(name) == expected,
                 'Pricing implementation differs from the archived parent implementation')
    for stage, path in attempts.items():
        attempt = _read(path)
        _require(attempt.get('stage') == stage and attempt.get('status') == 'passed'
                 and _zero(attempt.get('exit_code'))
                 and attempt.get('engine_snapshot_sha256') == manifest['engine_snapshot_sha256'],
                 'Original ' + stage + ' process did not complete with the parent engine')
        verify_file(_absolute(attempt.get('log'), 'Original phase log'),
                    attempt.get('log_sha256'), 'Original phase log')

    parameters = _read(evidence_root / 'selections/selection-session.json')
    _parameters(parameters, manifest)
    _require(_digest(revision.get('selection_parameters')) == _digest(parameters),
             'Selection revision changes the original session parameters')
    model = _read(evidence_root / 'estimated/problem.json')
    _require(_digest(model) == parameters['problem_sha256'],
             'Parent selection session has a different complete model')
    enumeration = evidence_root / 'source/plans' / (
        'selection-enumeration.json' if manifest.get('complete_plan_candidate_gate')
        else 'native-enumeration.json')
    _require(generation['artifact_sha256'].get(str(enumeration)) == evidence.get(str(enumeration))
             and str(enumeration) in evidence
             and _digest(_read(enumeration)) == parameters['enumeration_sha256'],
             'Parent selection session has a different admitted candidate domain')
    selector_root = _absolute(revision.get('selector_repository'), 'Selector repository')
    selector_pins = revision.get('selector_implementation_sha256')
    _require(isinstance(selector_pins, dict)
             and {str(selector_root / name) for name in SELECTOR_MODULES} <= set(selector_pins),
             'Revision omits the actual selector implementation')
    _require(isinstance(revision.get('selector_commit'), str)
             and re.fullmatch('[0-9a-f]{40}', revision['selector_commit']) is not None,
             'Revision must record the selector source commit')
    pins(selector_pins, 'Revised selector implementation')
    if require_selection_complete:
        _require(completion_path.is_file(), 'Revised selection is not complete')
        completion = _read(completion_path)
        _require(completion.get('status') == 'passed'
                 and completion.get('selection_revision_sha256') == evidence[str(revision_path)]
                 and completion.get('problem_sha256') == estimate['problem_sha256']
                 and completion.get('query_timings_used_for_selection') is False,
                 'Selection completion does not bind this revision and parent model')
        _require(completion.get('method_budget_cases') == len(parameters['budgets']) * len(parameters['methods'])
                 and type(completion.get('method_budget_cases')) is int,
                 'Revised selection lacks the original method/budget domain')
        new_session_path = decision_root / 'selections/selection-session.json'
        _require(new_session_path.is_file()
                 and _digest(_read(new_session_path)) == _digest(parameters),
                 'Revised selection session differs from the original domain or limits')
        verify_file(decision_root / 'selection-summary.json', completion.get('summary_sha256'),
                    'Revised selection summary')
        evidence[str(new_session_path)] = _sha(new_session_path)
        evidence[str(completion_path)] = _sha(completion_path)
        attempt_path = decision_root / 'selection-attempt.json'
        _require(attempt_path.is_file(), 'Revised selection process has no completed attempt')
        attempt = _read(attempt_path)
        _require(attempt.get('stage') == 'select' and attempt.get('status') == 'passed'
                 and _zero(attempt.get('exit_code'))
                 and attempt.get('selection_revision_sha256') == evidence[str(revision_path)]
                 and attempt.get('problem_sha256') == estimate['problem_sha256']
                 and attempt.get('selector_commit') == revision['selector_commit'],
                 'Revised selection process did not complete with this revision and model')
        evidence[str(attempt_path)] = _sha(attempt_path)
    return dict(decision_root=decision_root, evidence_root=evidence_root,
                source_root=evidence_root / 'source', problem_path=evidence_root / 'estimated/problem.json',
                enumeration_path=enumeration,
                parent_manifest=manifest, revision=revision, evidence_sha256=evidence)
