"""Bounded exploration of automatic complete-query plans, without reward labels.

This is a measurement schedule, not a deployment selection or a benefit model.
Query exposure is frequency times an independently measured baseline cost.
Storage estimates bound incremental exploration relative to candidates already
measured; a new experimental clone may also have to rebuild those old objects.
"""
import argparse
import copy
from collections import Counter
from fractions import Fraction
import hashlib
import json
from pathlib import Path


def _number(value, name):
    if value is None or isinstance(value, bool):
        raise ValueError(name + ' must be an explicit nonnegative finite number')
    try:
        result = Fraction(str(value))
    except (ValueError, ZeroDivisionError, TypeError) as error:
        raise ValueError(name + ' must be an explicit nonnegative finite number') from error
    if result < 0:
        raise ValueError(name + ' must be nonnegative')
    return result


def _integer(value, name):
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(name + ' must be a nonnegative integer')
    return value


def _names(values, name):
    if not isinstance(values, (list, tuple, set, frozenset)) or any(
            not isinstance(value, str) or not value for value in values):
        raise ValueError(name + ' must contain nonempty identifiers')
    return set(values)


def _json_number(number):
    return number.numerator if number.denominator == 1 else str(number)


def schedule_measurements(prepared, candidate_by_id, storage_estimates, query_exposure, *,
                          measured_candidates=(), measured_plan_ids=(), max_new_candidates=12,
                          max_new_storage_bytes=268435456, max_plans=64):
    """Schedule entire dependency-closed plans under incremental build limits.

    Storage values are explicit byte quantities, directly or in estimated_bytes.
    Missing/None quantities remain unknown. Plans with an unknown *new* object
    cannot satisfy the build-space cap. Unknown old-object space is reported,
    not imputed. No singleton gains, candidate winners or reference solutions
    are accepted as inputs. Already measured plan IDs are omitted explicitly.
    """
    for value, name in ((max_new_candidates, 'max_new_candidates'),
                        (max_new_storage_bytes, 'max_new_storage_bytes'), (max_plans, 'max_plans')):
        _integer(value, name)
    known = set(candidate_by_id)
    measured = _names(measured_candidates, 'measured_candidates')
    measured_plans = _names(measured_plan_ids, 'measured_plan_ids')
    if not measured <= known:
        raise ValueError('Previously measured candidate is absent from the supplied pool')
    sizes = {}
    for cid in known:
        value = storage_estimates.get(cid)
        if isinstance(value, dict):
            value = value.get('estimated_bytes')
        if value is not None:
            sizes[cid] = _number(value, cid + '.estimated_bytes')
    exposure = {qid: _number(value, qid + '.exposure') for qid, value in query_exposure.items()
                if value is not None}
    jobs = {job['id']: job for job in prepared.get('jobs', [])}
    if len(jobs) != len(prepared.get('jobs', [])):
        raise ValueError('Prepared job IDs must be unique')

    def close(required):
        closure, visiting, completed = set(), set(), set()
        stack = [(cid, False) for cid in sorted(required, reverse=True)]
        while stack:
            cid, exiting = stack.pop()
            if exiting:
                visiting.remove(cid)
                completed.add(cid)
                continue
            if cid in completed:
                continue
            if cid not in known:
                raise ValueError('unknown_candidate_or_dependency:' + cid)
            if cid in visiting:
                raise ValueError('candidate_dependency_cycle:' + cid)
            visiting.add(cid)
            closure.add(cid)
            dependencies = _names(candidate_by_id[cid].get('requires', []), cid + '.requires')
            stack.append((cid, True))
            stack.extend((dep, False) for dep in sorted(dependencies, reverse=True))
        return frozenset(closure)

    records, omissions, seen_ids = [], [], set()
    for plan in prepared.get('pending_plans', []):
        pid, qid = plan.get('id'), plan.get('query_id')
        if not isinstance(pid, str) or not pid or pid in seen_ids:
            raise ValueError('Pending plan IDs must be nonempty and unique')
        seen_ids.add(pid)
        try:
            if not isinstance(qid, str) or not qid:
                raise ValueError('invalid_query_id')
            if pid in measured_plans:
                raise ValueError('plan_already_measured')
            if plan.get('semantic_check') != 'passed' or plan.get('cost_scope') not in (
                    'whole_query', 'whole_query_pipeline'):
                raise ValueError('not_a_supported_complete_plan')
            if 'cost' in plan:
                raise ValueError('pending_plan_has_cost; supply unpriced proposals, not model winners')
            required = _names(plan.get('requires'), 'plan.requires')
            if not required:
                raise ValueError('empty_required_candidate_set')
            explicit = _names(plan.get('explicit_views', list(required)), 'plan.explicit_views')
            if not explicit or not explicit <= required:
                raise ValueError('explicit_views_not_in_requires')
            closure = close(required)
            components = plan.get('evidence', {}).get('components', [])
            changed_jobs = [component['job_id'] for component in components if 'job_id' in component]
            if not changed_jobs or any(jid not in jobs or not jobs[jid].get('cypher') for jid in changed_jobs):
                raise ValueError('missing_complete_query_text')
            if qid not in exposure:
                raise ValueError('query_exposure_unknown')
            if exposure[qid] == 0:
                raise ValueError('zero_query_exposure')
            # Names do not encode priorities. Tie-break by definitions and text;
            # physical IDs are used only to distinguish otherwise identical data.
            stable = [sorted(candidate_by_id[cid].get('definition_key', cid) for cid in closure),
                      [jobs[jid]['cypher'] for jid in changed_jobs], plan.get('usage_ids', [])]
            tie = hashlib.sha256(json.dumps(stable, sort_keys=True).encode()).hexdigest()
            records.append({'plan': plan, 'id': pid, 'query': qid, 'requires': closure,
                            'arity': len(explicit), 'tie': tie, 'jobs': changed_jobs})
        except (ValueError, KeyError, TypeError) as error:
            omissions.append({'id': pid, 'query_id': qid, 'reasons': [str(error)]})

    selected, selected_ids, available = [], set(), set(measured)
    new_bytes = Fraction(0)
    group_visits, arity_visits = Counter(), Counter()
    query_ids = sorted({row['query'] for row in records}, key=lambda qid: (-exposure[qid], qid))
    by_query = {qid: [row for row in records if row['query'] == qid] for qid in query_ids}

    def incremental(row):
        new = row['requires'] - available
        unknown = new - sizes.keys()
        amount = None if unknown else sum((sizes[cid] for cid in new), Fraction(0))
        reasons = []
        if unknown:
            reasons.append('new_candidate_storage_unknown')
        if len((available - measured) | new) > max_new_candidates:
            reasons.append('max_new_candidates')
        if amount is not None and new_bytes + amount > max_new_storage_bytes:
            reasons.append('max_new_storage_bytes')
        return new, unknown, amount, reasons

    while len(selected) < max_plans:
        progressed = False
        # A full fresh-candidate pass precedes the zero-increment pass. Existing
        # candidates cannot consume the whole plan cap merely because bytes=0.
        # Recompute after each choice so shared dependencies are charged once.
        for fresh in (True, False):
            for qid in query_ids:
                feasible = []
                for row in by_query[qid]:
                    if row['id'] in selected_ids:
                        continue
                    new, _, amount, reasons = incremental(row)
                    if reasons or bool(new) != fresh:
                        continue
                    key = (group_visits[qid, row['requires']], arity_visits[qid, row['arity']],
                           amount, len(new), row['tie'], row['id'])
                    feasible.append((key, row, new, amount))
                if not feasible:
                    continue
                _, row, new, amount = min(feasible, key=lambda item: item[0])
                selected.append(row)
                selected_ids.add(row['id'])
                available.update(new)
                new_bytes += amount
                group_visits[qid, row['requires']] += 1
                arity_visits[qid, row['arity']] += 1
                progressed = True
                if len(selected) == max_plans:
                    break
            if len(selected) == max_plans:
                break
        if not progressed:
            break

    for row in records:
        if row['id'] in selected_ids:
            continue
        _, unknown, _, reasons = incremental(row)
        if len(selected) == max_plans:
            reasons.append('max_plans')
        omissions.append({'id': row['id'], 'query_id': row['query'],
                          'requires': sorted(row['requires']), 'unknown_storage_candidates': sorted(unknown),
                          'reasons': reasons or ['not_scheduled']})
    chosen = set().union(*(row['requires'] for row in selected))
    new = chosen - measured
    assert len(new) <= max_new_candidates and new_bytes <= max_new_storage_bytes
    scheduled = copy.deepcopy(prepared)
    scheduled['pending_plans'] = []
    for row in selected:
        plan = copy.deepcopy(row['plan'])
        plan['requires'] = sorted(row['requires'])
        plan['dependency_ids'] = sorted(row['requires'] - set(plan.get('explicit_views', row['requires'])))
        scheduled['pending_plans'].append(plan)
    needed_jobs = {jid for row in selected for jid in row['jobs']}
    scheduled['jobs'] = [copy.deepcopy(job) for job in prepared.get('jobs', []) if job['id'] in needed_jobs]
    scheduled['job_records'] = {jid: copy.deepcopy(record) for jid, record in prepared.get('job_records', {}).items()
                                if jid in needed_jobs}
    original_counts = Counter(plan.get('query_id') for plan in prepared.get('pending_plans', []))
    selected_counts = Counter(row['query'] for row in selected)
    for qid, details in scheduled.get('queries', {}).items():
        if selected_counts[qid] < original_counts[qid]:
            details.update(complete=False, generation_complete=False, truncated=True)
            details['truncation_reasons'] = sorted(set(details.get('truncation_reasons', [])) | {'measurement_schedule'})
        details['pending_count'] = selected_counts[qid]
        details.setdefault('counts', {})['pending_plans'] = selected_counts[qid]
    scope = ('Experimental exploration only; no benefit estimate or approximation guarantee. '
             'Unknown or omitted plans remain unknown. Incremental storage is estimated relative to '
             'already measured candidates, not a deployment or actual clone-allocation bound.')
    scheduled['measurement_schedule'] = {'strategy': 'exposure_round_robin_new_candidates_and_physical_groups_v1',
        'scope': scope, 'input_plans': len(seen_ids), 'scheduled_plans': len(selected),
        'scheduled_queries': len(selected_counts), 'new_candidates': len(new),
        'estimated_new_storage_bytes': _json_number(new_bytes)}
    return {'format': 'automatic_measurement_schedule_v1', 'scope': scope,
            'candidate_ids': sorted(chosen), 'new_candidate_ids': sorted(new),
            'measured_candidates': sorted(measured), 'selected_plan_ids': [row['id'] for row in selected],
            'estimated_new_storage_bytes': _json_number(new_bytes),
            'estimated_selected_storage_bytes': _json_number(sum((sizes[cid] for cid in chosen), Fraction(0)))
                 if chosen <= sizes.keys() else None,
            'unknown_selected_storage_candidates': sorted(chosen - sizes.keys()),
            'limits': {'max_new_candidates': max_new_candidates,
                       'max_new_storage_bytes': max_new_storage_bytes, 'max_plans': max_plans},
            'query_exposure': {qid: str(value) for qid, value in sorted(exposure.items())},
            'query_selected_plans': dict(sorted(selected_counts.items())),
            'omitted_plans': sorted(omissions, key=lambda row: row['id']),
            'omitted_candidates': sorted(known - chosen),
            'unexplored_candidates': sorted(known - chosen - measured),
            'prepared': scheduled}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('prepared', 'candidates', 'storage-estimates', 'query-exposure', 'output'):
        parser.add_argument('--' + name, required=True, type=Path)
    parser.add_argument('--measured-candidates', type=Path)
    parser.add_argument('--measured-plan-ids', type=Path)
    parser.add_argument('--max-new-candidates', type=int, default=12)
    parser.add_argument('--max-new-storage-bytes', type=int, default=268435456)
    parser.add_argument('--max-plans', type=int, default=64)
    args = parser.parse_args(argv)
    def read(path):
        return json.loads(path.read_text()) if path else []
    candidates = read(args.candidates)
    if isinstance(candidates, dict) and 'candidates' in candidates:
        candidates = candidates['candidates']
    if isinstance(candidates, list):
        candidates = {candidate['id']: candidate for candidate in candidates}
    result = schedule_measurements(read(args.prepared), candidates, read(args.storage_estimates),
        read(args.query_exposure), measured_candidates=read(args.measured_candidates),
        measured_plan_ids=read(args.measured_plan_ids), max_new_candidates=args.max_new_candidates,
        max_new_storage_bytes=args.max_new_storage_bytes, max_plans=args.max_plans)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2, sort_keys=True) + '\n')
    print(json.dumps(result['prepared']['measurement_schedule'], sort_keys=True))


if __name__ == '__main__':
    main()
