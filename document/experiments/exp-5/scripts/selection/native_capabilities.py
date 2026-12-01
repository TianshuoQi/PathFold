"""Audit native registration without executing or choosing query plans.

An enumerated source may be semantically valid while its physical FILL shape
is outside the engine's registration contract. Preserve every such failure
and its dependent definitions before forming the common selectable pool.
"""
import copy
import hashlib
import json
from pathlib import Path
import re

from .generated_costs import catalog_fills
from .select import digest


VERSION = 'complete_native_registration_before_plan_generation_v1'
MANIFEST_GATE = 'complete_metadata_catalog_no_witness_queries_or_cost_search'
SCOPE_KEYS = ('status', 'input_candidates', 'registered_candidates', 'retained_candidates',
              'excluded_definitions', 'scope', 'prices_consumed')
GATE_ARTIFACTS = ('input.json', 'result.json', 'schema.yaml', 'budget-admission.json',
                  'before-enumeration.json', 'native-builds.json', 'native-enumeration.json',
                  'eligible-enumeration.json')


def validate_priced_scope(gate, candidates):
    """Independent pricing accepts only a subset of the attested native pool."""
    registered = gate.get('registered_native_ids')
    excluded = gate.get('excluded_definitions')
    if (gate.get('version') != VERSION or
            gate.get('status') != 'passed_explicit_native_capability_gate' or
            gate.get('prices_consumed') is not False or gate.get('history_queries_unchanged') is not True or
            not isinstance(registered, list) or not isinstance(excluded, dict) or
            any(not isinstance(cid, str) for cid in registered) or
            len(registered) != len(set(registered)) or not isinstance(gate.get('scope'), str)):
        raise ValueError('Incomplete physical native capability evidence')
    rejected_native = {row.get('native_candidate_id') for row in excluded.values()}
    if any(candidate['id'] not in registered or candidate['id'] in rejected_native or
           candidate.get('enumerated_candidate_id') in excluded for candidate in candidates):
        raise ValueError('Priced candidates differ from the registered native capability pool')


def verify_generation_gate(source, manifest, generation):
    """A declared capability protocol cannot lose its required audit files."""
    folder = Path(source) / 'native-capabilities'
    if not (manifest.get('native_registration_gate') or
            generation.get('native_capability_scope') or folder.exists()):
        return None  # Explicit compatibility with older experiments.
    if (manifest.get('native_registration_gate') != MANIFEST_GATE or
            not isinstance(generation.get('native_capability_scope'), dict)):
        raise ValueError('Native capability protocol declaration is missing or inconsistent')
    completed = folder / 'completed.json'
    if not completed.is_file():
        raise ValueError('Native capability audit is missing')
    audit = json.loads(completed.read_text())
    if (audit.get('version') != VERSION or
            audit.get('status') != 'passed_explicit_native_capability_gate' or
            audit.get('prices_consumed') is not False or
            audit.get('history_queries_unchanged') is not True or
            generation['native_capability_scope'] != {key: audit.get(key) for key in SCOPE_KEYS}):
        raise ValueError('Native capability generation scope differs from its completed audit')
    artifacts = audit.get('artifact_sha256', {})
    required = {str(folder / name) for name in GATE_ARTIFACTS}
    if not required <= set(artifacts):
        raise ValueError('Native capability audit omits required artifacts')
    hashes = generation.get('artifact_sha256', {})
    completed_hash = hashlib.sha256(completed.read_bytes()).hexdigest()
    for filename, expected in {**artifacts, str(completed): completed_hash}.items():
        path = Path(filename)
        if (hashes.get(filename) != expected or not path.is_file() or
                hashlib.sha256(path.read_bytes()).hexdigest() != expected):
            raise ValueError('Native capability artifact is omitted or changed: ' + filename)
    return audit


def registration_input(builds):
    candidates = []
    for cid, build in sorted(builds.items()):
        properties, relations = [], []
        for branch in build['branches']:
            columns = list(branch['value_columns'])
            if branch.get('presence_column'):
                columns.append(branch['presence_column'])
            properties.extend(dict(table=branch['target'], property=column) for column in columns)
            if any(re.match(r'\s*CREATE\s+REL\s+TABLE\b', ddl, re.I) for ddl in branch['ddl']):
                relations.append(branch['target'])
        candidates.append(dict(id=cid, fills=catalog_fills({cid: build}),
                               properties=properties, relations=relations))
    return dict(candidates=candidates, queries=[])


def registration_decisions(job, raw):
    """Require the whole catalog to be inspected, even after failed entries."""
    expected = [candidate['id'] for candidate in job['candidates']]
    rows = raw.get('candidates', [])
    if (job.get('queries') != [] or len(expected) != len(set(expected)) or
            raw.get('complete') is not True or raw.get('compile_only') is not True or
            raw.get('executes_queries') is not False or raw.get('executes_fills') is not False or
            raw.get('opens_database') is not False or raw.get('simulates_ready') is not True or
            raw.get('queries') != [] or raw.get('raw_candidate_count') != len(expected) or
            [row.get('id') for row in rows] != expected or
            any(type(row.get('registered')) is not bool for row in rows)):
        raise ValueError('Native capability probe must inspect every candidate without queries or execution')
    registered = [row['id'] for row in rows if row['registered']]
    if (raw.get('catalog_candidate_ids') != registered or
            raw.get('registered_candidate_count') != len(registered)):
        raise ValueError('Native capability catalog identity differs from registration decisions')
    failures = {}
    for row in rows:
        if row['registered']:
            if not row.get('index_entries') or not row.get('physical_reads'):
                raise ValueError('Registered candidate lacks owned native definitions')
        elif (row.get('failure_stage') != 'register' or not isinstance(row.get('error'), str)
              or not row['error'] or row.get('index_entries') or row.get('physical_reads')):
            raise ValueError('Failed native registration must retain its error and remove all partial branches')
        else:
            failures[row['id']] = copy.deepcopy(row)
    return failures, dict(version=VERSION, status='complete_registration_audit',
        input_candidates=len(expected), registered_candidates=len(registered),
        rejected_candidates=failures, input_definitions_sha256=digest(job['candidates']),
        registered_native_ids=registered, prices_consumed=False, implicit_rewrite_searches=0,
        business_queries_executed=0, fills_executed=0)


def eligible_enumeration(enumeration, native, failures, audit):
    mapping = {row['id']: row['enumerated_candidate_id'] for row in native['candidates']}
    candidates = {row['id']: row for row in enumeration['candidates']}
    if (len(mapping) != len(native['candidates']) or len(set(mapping.values())) != len(mapping) or
            set(mapping.values()) != set(candidates) or set(failures) - set(mapping) or
            set(mapping) != set(audit['registered_native_ids']) | set(failures)):
        raise ValueError('Native registration must cover the exact supplied logical pool')
    decisions = {mapping[cid]: dict(status='native_registration_unsupported',
        native_candidate_id=cid, error=row['error']) for cid, row in failures.items()}
    retained = set(candidates) - set(decisions)
    while True:
        blocked = {cid: sorted(set(candidates[cid].get('requires', [])) - retained)
                   for cid in retained if set(candidates[cid].get('requires', [])) - retained}
        if not blocked:
            break
        for cid, missing in blocked.items():
            decisions[cid] = dict(status='native_dependency_unavailable', missing_requires=missing)
        retained.difference_update(blocked)
    result = copy.deepcopy(enumeration)
    result['candidates'] = [row for row in result['candidates'] if row['id'] in retained]
    result['uses'] = [row for row in result.get('uses', []) if set(row['candidate_ids']) <= retained]
    if 'conflicts' in result:
        result['conflicts'] = [group for group in result['conflicts'] if set(group) <= retained]
    result.pop('candidate_workload', None)
    evidence = dict(audit, status='passed_explicit_native_capability_gate',
        retained_candidates=len(retained), excluded_definitions=decisions,
        input_uses=len(enumeration.get('uses', [])), retained_uses=len(result['uses']),
        history_queries_unchanged=result.get('input') == enumeration.get('input'),
        scope='same_registered_physical_pool_for_all_methods; unsupported_shapes_reported_separately',
        runtime_feedback_used=False)
    result['native_capability_evidence'] = evidence
    return result, evidence
