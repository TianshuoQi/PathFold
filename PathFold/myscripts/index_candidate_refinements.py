"""Generic physical refinements of bound, parameter-independent candidates.

Refinement passes see only the automatic enumeration. Manual definitions belong
to the independent coverage checker, never to this generation pipeline. A new
source does not inherit its parent's binding certificate: the optional fixture
validator checks its own source and native FILL in a disposable empty catalog.
That certificate establishes executability, not nonempty result equivalence.
"""
import copy
import hashlib
import json
from pathlib import Path
import subprocess


def _imports():
    if __package__:
        from .enumerate_bi_history import (
            validate_candidate_parameter_independence, validate_computation_source)
    else:
        from enumerate_bi_history import (
            validate_candidate_parameter_independence, validate_computation_source)
    return validate_candidate_parameter_independence, validate_computation_source


def assign_candidate_ids(enumeration):
    """Attach the same stable IDs as the public enumeration report writer."""
    by_definition = {c['definition_key']: 'I-' + hashlib.sha256(
        c['definition_key'].encode()).hexdigest()[:16]
        for c in enumeration['candidates']}
    if len(by_definition) != len(enumeration['candidates']):
        raise ValueError('Duplicate physical candidate definition')
    if len(set(by_definition.values())) != len(by_definition):
        raise ValueError('Candidate ID hash collision')
    for candidate in enumeration['candidates']:
        candidate['id'] = by_definition[candidate['definition_key']]
    for use in enumeration.get('uses', []):
        use['candidate_ids'] = [by_definition[key] for key in use['definitions']]
    return enumeration


def refine_candidates(enumeration, *, passes=None, validator=None):
    """Apply generic passes, validate new definitions, and withhold unbound uses.

    A validator receives ``(result, new_candidates)`` and returns per-ID evidence.
    With no validator, new definitions remain visible as pending proposals but
    cannot enter the cost/selection plan universe. Original candidates and their
    certificates are preserved. Passes may only append candidate definitions.
    """
    validate_parameters, validate_source = _imports()
    validate_parameters(enumeration)
    if passes is None:
        if __package__:
            from .index_candidate_domains import enrich_demand_domains
            from .index_candidate_domain_reads import enrich_domain_reads
            from .index_candidate_partitions import enrich_label_partitions
        else:
            from index_candidate_domains import enrich_demand_domains
            from index_candidate_domain_reads import enrich_domain_reads
            from index_candidate_partitions import enrich_label_partitions
        passes = [enrich_demand_domains, enrich_domain_reads, enrich_label_partitions]
    before = {c['id']: copy.deepcopy(c) for c in enumeration['candidates']}
    result = enumeration
    pass_records = []
    for transform in passes:
        old_count, old_uses = len(result['candidates']), len(result.get('uses', []))
        result = transform(result)
        pass_records.append({'rule_pass': transform.__name__,
                             'added_candidates': len(result['candidates']) - old_count,
                             'added_uses': len(result.get('uses', [])) - old_uses})
    after = {c['id']: c for c in result['candidates']}
    if len(after) != len(result['candidates']):
        raise ValueError('Refinement produced duplicate candidate IDs')
    if any(after.get(cid) != candidate for cid, candidate in before.items()):
        raise ValueError('A physical refinement changed or removed an original candidate')
    validate_parameters(result)
    new = [c for c in result['candidates'] if c['id'] not in before]
    for candidate in new:
        expected = 'I-' + hashlib.sha256(candidate['definition_key'].encode()).hexdigest()[:16]
        if candidate['id'] != expected:
            raise ValueError('Refined candidate ID does not match its definition')
        validate_source(candidate['source_query'], candidate['id'])
        # Never transfer an ancestor's binding or execution certificate.
        candidate['validation'] = {**candidate.get('validation', {}),
                                   'source_binding': 'pending',
                                   'execution_equivalence': 'not_checked_per_candidate',
                                   'performance': 'not_measured'}
    evidence = validator(result, new) if validator and new else {}
    accepted = set(before)
    for candidate in new:
        record = evidence.get(candidate['id'], {})
        if record.get('source_binding') == 'passed':
            candidate['validation']['source_binding'] = 'passed'
            accepted.add(candidate['id'])
        elif record:
            candidate['validation']['source_binding'] = 'failed'
        candidate['validation']['refinement_source_validation'] = record or {
            'status': 'pending', 'scope': 'No empty-catalog source/FILL validator was supplied'}
    uses = result.get('uses', [])
    rejected = [u for u in uses if not set(u['candidate_ids']) <= accepted]
    result['uses'] = [u for u in uses if set(u['candidate_ids']) <= accepted]
    result['physical_refinement'] = {
        'format': 'bound_candidate_physical_refinements_v1',
        'manual_definitions_used': False, 'passes': pass_records,
        'base_candidate_count': len(before), 'added_candidate_count': len(new),
        'source_and_fill_validated': len(accepted) - len(before),
        'withheld_usage_count': len(rejected),
        'execution_equivalence': 'Requires nonempty complete-query differential tests',
    }
    result.pop('candidate_workload', None)
    return result


def validate_refinement_sources(enumeration, candidates, *, runner, folder,
                                timeout=45):
    """Run new sources and native builds in isolated empty-schema fixtures.

    The fixture executable accepts no database path. Full process input, output,
    errors, schema/source hashes and the resolved engine fingerprint are retained.
    Each candidate receives its own fixture so one invalid source cannot prevent
    independent candidates from being checked.
    """
    import yaml
    if __package__:
        from .export_index_fill_document import render_candidate, schema_commands
        from .index_runtime_batches import runner_environment
        from .measure_index_runtime import EngineGuard
    else:
        from export_index_fill_document import render_candidate, schema_commands
        from index_runtime_batches import runner_environment
        from measure_index_runtime import EngineGuard
    runner, folder = Path(runner).resolve(), Path(folder)
    if not runner.is_file():
        raise ValueError('Build the isolated index_rewrite_fixture_runner: ' + str(runner))
    folder.mkdir(parents=True, exist_ok=True)
    schema_path = Path(enumeration['input']['schema'])
    schema_bytes = schema_path.read_bytes()
    schema = yaml.safe_load(schema_bytes)
    projections = [p for q in enumeration['input'].get('queries', [])
                   for p in q.get('computation_source_spec', {}).get('catalog_projections', [])]
    setup = schema_commands(schema, projections)
    primary_keys = {n['type_name']: n['primary_keys'][0]
                    for n in schema['schema']['vertex_types'] if len(n['primary_keys']) == 1}
    guard = EngineGuard(runner)
    evidence = {}
    for candidate in candidates:
        cid = candidate['id']
        record = {'source_binding': 'failed', 'status': 'failed',
                  'scope': 'Source query and native FILL on an empty disposable schema; not result equivalence',
                  'source_sha256': hashlib.sha256(candidate['source_query'].encode()).hexdigest(),
                  'schema_sha256': hashlib.sha256(schema_bytes).hexdigest(),
                  'engine_fingerprint': guard.digest}
        try:
            branches = render_candidate(candidate, primary_keys)
            commands, seen = list(setup), set(setup)
            for branch in branches:
                for ddl in branch['ddl']:
                    if ddl not in seen:
                        commands.append(ddl)
                        seen.add(ddl)
                commands.append(branch['fill'])
            job = {'commands': commands, 'queries': [
                {'id': cid, 'cypher': candidate['source_query']}]}
            ip, op, lp = (folder / (cid + suffix) for suffix in ('-input.json', '-output.json', '.log'))
            ip.write_text(json.dumps(job, ensure_ascii=False, indent=2) + '\n')
            if op.exists():
                op.unlink()
            guard.verify()
            with lp.open('w') as output:
                process = subprocess.run([str(runner), str(ip.resolve()), str(op.resolve())],
                                         stdout=output, stderr=subprocess.STDOUT,
                                         env=runner_environment(), timeout=timeout)
            guard.verify()
            record['process_status'] = process.returncode
            rows = json.loads(op.read_text()).get('queries', []) if op.exists() else []
            if (process.returncode == 0 and len(rows) == 1 and rows[0].get('id') == cid
                    and rows[0].get('ok') is True):
                record.update(source_binding='passed', status='empty_source_and_fill_passed',
                              native_branch_count=len(branches))
            else:
                record['error'] = rows[0].get('error', '') if rows else lp.read_text(errors='replace')[-4000:]
        except (ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as error:
            record['error'] = str(error)
        evidence[cid] = record
    guard.verify(full=True)
    (folder / 'validation.json').write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + '\n')
    return evidence
