"""Bounded composition of verified index usages into whole-query cost plans.

A Usage is an indivisible enumerator proof, possibly reading several indexes.
Different Usage alternatives for the same QueryPart are never merged. Across
parts, composition still requires a boundary-preserving rewrite and whole-query
oracle validation; disjoint physical index IDs alone establish nothing.
"""

from collections import Counter, deque
from fractions import Fraction
import hashlib
import itertools
import json


SUPPORTED_SCOPES = [
    "one enumerator-verified Usage atom per component QueryPart, including atomic multi-index usages",
    "cross-part usages validated by a boundary-preserving whole-query oracle",
    "independent UNION branches validated by a branch-preserving whole-query oracle",
    "one prefix per component plus local usages strictly after its replaced-through part",
    "explicit source-pipeline components priced as one complete business query",
]
UNSUPPORTED_SCOPES = [
    "merging independent singleton Usage proofs within the same QueryPart",
    "overlapping prefixes or local usages inside a replaced prefix",
    "inferring read usages from physical build/materialization dependencies",
    "uncosted or unvalidated rewrites outside the supplied Usage and oracle universe",
]


def _digest(value):
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    return hashlib.sha256(encoded).hexdigest()[:20]


def _limit(value, name):
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(name + " must be a nonnegative integer; zero means zero work")
    return value


def _atom(use, candidates):
    try:
        owner, single, part = use["source"].rsplit("/", 2)
        single, part = int(single), int(part)
    except (KeyError, ValueError, AttributeError) as error:
        raise ValueError("Usage source must end in /single_query_index/query_part_index") from error
    if not owner or single < 0 or part < 0:
        raise ValueError("Usage has an invalid owner or QueryPart")
    scope = use.get("scope", "local")
    if scope not in ("local", "prefix"):
        raise ValueError("Unsupported Usage scope: " + str(scope))
    ids, definitions, reads = use.get("candidate_ids", []), use.get("definitions", []), use.get("reads", [])
    if (not all(isinstance(values, list) for values in (ids, definitions, reads)) or
            not ids or len(ids) != len(definitions) or len(ids) != len(reads)):
        raise ValueError("Usage candidate_ids, definitions and reads must be nonempty parallel arrays")
    covered = set()
    for identifier, definition, read in zip(ids, definitions, reads):
        if not isinstance(read, dict):
            raise ValueError("Each Usage read must be an object")
        if identifier not in candidates or candidates[identifier].get("definition_key") != definition:
            raise ValueError("Usage references an unknown or mismatched physical definition")
        validation = candidates[identifier].get("validation", {})
        if (validation.get("semantic_proof") != "rule_checked_under_declared_contracts" or
                validation.get("source_binding") != "passed"):
            raise ValueError("Candidate lacks enumerator semantic and source-binding evidence")
        relationships = read.get("covered_relationships", [])
        if any(isinstance(r, bool) or not isinstance(r, int) or r < 0 for r in relationships):
            raise ValueError("Covered relationship identities must be nonnegative integers")
        if covered.intersection(relationships):
            raise ValueError("An atomic Usage has overlapping read relationship identities")
        covered.update(relationships)
    if covered.intersection(use.get("remaining_relationships", [])):
        raise ValueError("Usage covered and remaining relationship identities overlap")
    end = use.get("replaced_through_part", part) if scope == "prefix" else None
    if scope == "prefix" and (isinstance(end, bool) or not isinstance(end, int) or end != part or
                              not use.get("residual_query")):
        raise ValueError("Prefix Usage must identify its exact final part and complete residual")
    # Output/group expressions are shared by every use of this bound QueryPart
    # and may be very large. Hash its source identity plus the actual Usage
    # proof once, rather than repeatedly serializing the complete stage payload.
    identity = {key: use[key] for key in (
        "source", "scope", "definitions", "reads", "recoveries", "remaining_relationships",
        "remaining_filters", "aliases", "replaced_through_part", "residual_query") if key in use}
    return {"id": _digest(identity), "owner": owner, "single": single, "part": part,
            "scope": scope, "prefix_end": end, "physical_ids": frozenset(ids),
            "read_count": len(reads), "use": use}


def _compatible(atoms):
    for left, right in itertools.combinations(atoms, 2):
        if left["owner"] != right["owner"]:
            continue
        if left["single"] != right["single"]:
            # Each UNION branch has its own scope and cardinality. The complete
            # query oracle must preserve its set/bag operator and output schema.
            continue
        if left["part"] == right["part"]:
            return "same_part_requires_one_joint_usage_proof"
        if left["scope"] == right["scope"] == "prefix":
            return "overlapping_prefixes"
        for prefix, local in ((left, right), (right, left)):
            if prefix["scope"] == "prefix" and local["scope"] == "local" and local["part"] <= prefix["prefix_end"]:
                return "local_inside_replaced_prefix"
    return None


def _round_robin(groups):
    """Visit each nonempty group before returning to its next alternative."""
    streams = deque(iter(group) for group in groups)
    while streams:
        stream = streams.popleft()
        item = next(stream, None)
        if item is not None:
            streams.append(stream)
            yield item


def _physical_layers(atoms):
    """Do not spend every probe on different reads of the same physical set.

    All Usage proofs remain distinct. Grouping only changes exploration order;
    it never assumes that two reads of the same indexes have equal query cost.
    Group order follows proof identities, not arbitrary physical candidate IDs.
    """
    groups = {}
    for atom in atoms:
        groups.setdefault(atom["physical_ids"], []).append(atom)
    return list(_round_robin(groups.values()))


def _product_layer(groups, depth):
    """Yield product tuples whose maximum alternative index is exactly depth.

    Partition by the first position attaining depth. This avoids traversing
    the full smaller Cartesian product again just to discard old tuples.
    """
    for pivot, group in enumerate(groups):
        if depth >= len(group):
            continue
        choices = [range(min(depth, len(g))) for g in groups[:pivot]]
        choices.append((depth,))
        choices.extend(range(min(depth + 1, len(g))) for g in groups[pivot + 1:])
        for positions in itertools.product(*choices):
            yield tuple(group[position] for group, position in zip(groups, positions))


def _joint_layers(slots, size):
    # Every set of QueryParts gets its first representative before any set
    # explores its second alternatives. Recreate lazy combinations per layer;
    # never allocate the exponentially many QueryPart subsets or plan tuples.
    for depth in range(max((len(slot) for slot in slots), default=0)):
        inactive_before = []
        for position, slot in enumerate(slots):
            if len(slot) <= depth:
                inactive_before.append(slot)
                continue
            # This is the first selected slot with an alternative at depth.
            # Construct only subsets that can yield a tuple at this layer;
            # scanning every exhausted subset would hide exponential work
            # between two budget-accounted proposals.
            after = slots[position + 1:]
            minimum_left = max(0, size - 1 - len(after))
            maximum_left = min(size - 1, len(inactive_before))
            for left_count in range(minimum_left, maximum_left + 1):
                for left in itertools.combinations(inactive_before, left_count):
                    for right in itertools.combinations(after, size - 1 - left_count):
                        yield from _product_layer((*left, slot, *right), depth)


def _repeated_read_layers(slots):
    """Visit reuse of a physical set at every applicable stage early.

    These are ordinary verified Usage atoms, not merged same-part proofs.
    This only changes cost-independent exploration order; every proposal is
    still subject to compatibility, view/probe limits and the whole-query
    oracle. In particular, selecting an index once must not mean reading it
    only once when a bounded search has many unrelated local alternatives.
    """
    groups = {}
    for slot in slots:
        by_physical = {}
        for atom in slot:
            by_physical.setdefault(atom['physical_ids'], []).append(atom)
        for physical, variants in by_physical.items():
            groups.setdefault(physical, []).append(variants)
    streams = []
    for group in groups.values():
        if len(group) > 1:
            streams.append(_joint_layers(group, len(group)))
    yield from _round_robin(streams)


def enumerate_query_plans(query_id, uses, candidate_by_id, oracle, *, baseline,
                          component_query_ids=(), max_views=3, max_plans=256,
                          max_combinations=8192):
    """Generate deterministic proposals and validate/cost complete alternatives.

    ``oracle(bundle)`` returns ``status='ok'`` with a nonnegative complete-query
    ``cost``, or ``status='pending'`` without cost for batched planning. Both need
    ``semantic_check='passed'``, ``cost_scope='whole_query'`` (or
    ``'whole_query_pipeline'``), and ``requires`` containing every actually read
    physical index. Extra requires are deployment dependencies, not read uses.
    ``status='unsupported'`` leaves cost unknown and records the reason.

    max_plans limits accepted costed plus pending plans; max_combinations limits
    examined proposals, including structurally rejected combinations. max_views
    counts distinct physical candidates actually read, excluding dependencies.
    Baseline is returned unchanged and never consumes these alternative budgets.
    """
    if not isinstance(query_id, str) or not query_id:
        raise ValueError("query_id must be a nonempty string")
    uses = list(uses)
    for value, name in ((max_views, "max_views"), (max_plans, "max_plans"),
                        (max_combinations, "max_combinations")):
        _limit(value, name)
    allowed = set(component_query_ids) | {query_id}
    if any(not isinstance(owner, str) or not owner for owner in allowed):
        raise ValueError("Pipeline component query IDs must be nonempty strings")
    atoms, ignored, invalid = {}, 0, []
    for index, use in enumerate(uses):
        try:
            owner = use["source"].rsplit("/", 2)[0]
            if owner not in allowed:
                ignored += 1
                continue
            atom = _atom(use, candidate_by_id)
            atoms.setdefault(atom["id"], atom)
        except (KeyError, TypeError, ValueError) as error:
            invalid.append({"input_use_index": index, "reason": str(error)})
    atoms = sorted(atoms.values(), key=lambda a: (a["owner"], a["single"], a["part"], a["scope"], a["id"]))
    groups = {}
    for atom in atoms:
        groups.setdefault((atom["owner"], atom["single"], atom["part"]), []).append(atom)
    slots = [_physical_layers(group) for group in groups.values()]

    singleton = iter((atom,) for atom in _round_robin(slots))
    repeated = iter(_repeated_read_layers(slots))
    joint = deque(iter(_joint_layers(slots, size)) for size in range(2, len(slots) + 1))
    warmup = max(1, min(max_plans, max_combinations) // 2)

    def schedule():
        # Reserve opportunities for joint plans even with a large atomic list;
        # spread atomic probes across QueryParts and physical sets first, then
        # round-robin arities (2,3,...) and remaining atoms. Costs never affect
        # proposal order, so two-phase batches are reproducible and a joint
        # plan can be explored even when all its atomic savings are zero.
        for _ in range(warmup):
            atom = next(singleton, None)
            if atom is None:
                break
            yield atom
        single_open = True
        repeated_open = True
        while joint or single_open or repeated_open:
            if repeated_open:
                proposal = next(repeated, None)
                if proposal is None:
                    repeated_open = False
                else:
                    yield proposal
            for _ in range(len(joint)):
                stream = joint.popleft()
                proposal = next(stream, None)
                if proposal is not None:
                    joint.append(stream)
                    yield proposal
            if single_open:
                proposal = next(singleton, None)
                if proposal is None:
                    single_open = False
                else:
                    yield proposal

    costed, pending, unsupported = [], [], []
    rejections, truncation = Counter(), set()
    examined = oracle_attempts = atomic_attempted = 0
    attempted_parts, attempted_candidates = set(), set()
    proposal_stream = schedule()
    seen_proposals = set()
    exhausted = False
    while True:
        selected = next(proposal_stream, None)
        if selected is None:
            exhausted = True
            break
        # Reuse-first proposals are also present in the exhaustive layer
        # stream. Canonical identities prevent duplicate probes/budget charges.
        selected = tuple(sorted(selected, key=lambda a: (a['owner'], a['single'], a['part'], a['scope'], a['id'])))
        identity = tuple(a['id'] for a in selected)
        if identity in seen_proposals:
            continue
        seen_proposals.add(identity)
        if len(costed) + len(pending) >= max_plans:
            truncation.add("max_plans")
            break
        if examined >= max_combinations:
            truncation.add("max_combinations")
            break
        examined += 1
        reason = _compatible(selected)
        if reason:
            rejections[reason] += 1
            continue
        physical = sorted(set().union(*(a["physical_ids"] for a in selected)))
        if len(physical) > max_views:
            rejections["max_views"] += 1
            truncation.add("max_views")
            continue
        usage_ids = [a["id"] for a in selected]
        identifier = "joint-" + _digest([query_id, usage_ids])
        components = sorted({a["owner"] for a in selected})
        bundle = {"id": identifier, "query_id": query_id, "usage_ids": usage_ids,
                  "uses": [a["use"] for a in selected], "query_use_candidate_ids": physical,
                  "explicit_views": physical, "read_use_count": sum(a["read_count"] for a in selected),
                  "component_query_ids": components,
                  "composition": "atomic_usage" if len(selected) == 1 else "cross_part_or_pipeline_usages",
                  "semantic_check": "required_from_whole_query_oracle"}
        oracle_attempts += 1
        atomic_attempted += len(selected) == 1
        attempted_parts.update((a["owner"], a["single"], a["part"]) for a in selected)
        attempted_candidates.update(physical)
        answer = oracle(bundle)
        if not isinstance(answer, dict) or answer.get("status") not in ("ok", "pending", "unsupported"):
            raise ValueError("Oracle must return explicit ok, pending or unsupported status")
        if answer["status"] == "unsupported":
            unsupported.append({"id": identifier, "usage_ids": usage_ids,
                                "reason": answer.get("reason", "Whole-query rewrite or costing unsupported")})
            continue
        if (answer.get("semantic_check") != "passed" or
                answer.get("cost_scope") not in ("whole_query", "whole_query_pipeline")):
            raise ValueError("An accepted plan needs semantic validation and a complete-query cost scope")
        if any(owner != query_id for owner in components) and answer["cost_scope"] != "whole_query_pipeline":
            raise ValueError("Source components require complete business pipeline cost accounting")
        required = answer.get("requires")
        if (not isinstance(required, list) or any(not isinstance(x, str) for x in required) or
                not set(physical).issubset(required) or not set(required).issubset(candidate_by_id)):
            raise ValueError("Oracle requires must include all used candidates and only known physical IDs")
        plan = {key: bundle[key] for key in ("id", "query_id", "usage_ids", "explicit_views",
                                             "query_use_candidate_ids", "read_use_count", "component_query_ids", "composition")}
        plan.update({"requires": sorted(set(required)), "dependency_ids": sorted(set(required) - set(physical)),
                     "semantic_check": "passed", "cost_scope": answer["cost_scope"],
                     "evidence": answer.get("evidence", {}), "provenance": answer.get("provenance"),
                     "job_id": answer.get("job_id", identifier)})
        if answer["status"] == "pending":
            if "cost" in answer:
                raise ValueError("Pending plans must not contain placeholder costs")
            pending.append(plan)
        else:
            try:
                if isinstance(answer.get("cost"), bool):
                    raise ValueError
                cost = Fraction(str(answer["cost"]))
                if cost < 0:
                    raise ValueError
            except (KeyError, ValueError, ZeroDivisionError) as error:
                raise ValueError("Costed plans require an explicit finite nonnegative whole-query cost") from error
            plan["cost"] = str(cost)
            costed.append(plan)

    generation_complete = exhausted and not truncation and not invalid
    complete = generation_complete and not unsupported and not pending
    details = {"complete": complete, "generation_complete": generation_complete,
               "truncated": bool(truncation), "pending_count": len(pending),
               "limits": {"max_views": max_views, "max_plans": max_plans, "max_combinations": max_combinations},
               "scope": {"same_part": "one_verified_usage_atom", "cross_part": "whole_query_oracle_validates_boundaries",
                         "prefix": "one_per_component_and_before_other_local_parts",
                         "views": "distinct physical IDs actually read; build dependencies excluded",
                         "coverage_claim": "Only the supplied Usage atoms under this restricted composition contract; not all legal rewrites"},
               "exploration": {"strategy": "query_part_repeated_read_variant_layers_v2",
                               "atomic_order": "round robin QueryParts, then distinct physical sets before repeated read variants",
                               "joint_order": "interleave maximal repeated physical-set reads with arities, QueryPart subsets and variant layers",
                               "uses_cost_estimates": False,
                               "quality_guarantee": "None for an arbitrary unknown whole-query cost oracle under a finite probe budget"},
               "counts": {"input_uses": len(uses), "out_of_component_uses": ignored,
                          "unique_usage_atoms": len(atoms), "atomic_total": len(atoms),
                          "atomic_attempted": atomic_attempted, "unattempted_atomic_uses": len(atoms) - atomic_attempted,
                          "input_query_parts": len(slots), "attempted_query_parts": len(attempted_parts),
                          "input_physical_candidates": len(set().union(*(a["physical_ids"] for a in atoms))),
                          "attempted_physical_candidates": len(attempted_candidates),
                          "examined_combinations": examined, "oracle_attempts": oracle_attempts,
                          "priced_plans": len(costed), "pending_plans": len(pending)},
               "rejections": dict(sorted(rejections.items())), "truncation_reasons": sorted(truncation),
               "unsupported": unsupported, "invalid_input_uses": invalid}
    generation = {"complete": complete, "generation_complete": generation_complete,
                  "truncated": bool(truncation), "pending_count": len(pending),
                  "supported_scopes": SUPPORTED_SCOPES, "unsupported_scopes": UNSUPPORTED_SCOPES,
                  "queries": {query_id: details}}
    return {"baseline": baseline, "plans": costed, "pending_plans": pending, "plan_generation": generation}
