"""Reuse already generated keyed COUNT carriers across compatible queries.

This is a bounded, metadata-only generation pass. It neither discovers database
rewrites nor reads prices. Each accepted native DDL/FILL is parsed completely;
its ordered identity keys and COUNT(*) body are the source of the matching
contract. The initial supported consumers are unfiltered mandatory fixed-WALK
queries with one global COUNT(*). Other consumers keep their existing usages.
"""
from collections import Counter, defaultdict
import copy
import hashlib
import itertools

from selection.count_graph_semantics import build_count_catalog
from .enumerate_bi_history import annotate_workload


VERSION = 'cross_query_fixed_count_reuse_v1'


def _count_star(expression):
    return (expression.get('kind') == 5 and expression.get('name') in ('COUNT', 'COUNT_STAR')
            and expression.get('distinct') is False and expression.get('children') == []
            and expression.get('type') == 'INT64')


def _supported(query, parts, uses):
    if query.get('role', 'workload') == 'computation_source':
        return 'computation_source_is_not_an_extra_workload_request'
    if query.get('parameter_types') or query.get('computation_source_query_ids') or query.get('depends_on'):
        return 'parameters_or_external_computation_sources'
    if len(parts) != 1 or not parts[0][0].endswith('/0/0'):
        return 'multiple_query_parts_or_union'
    part = parts[0][1]
    if part.get('unsupported_reason') or part.get('input_bindings') or part.get('predicates'):
        return 'unsupported_correlated_or_filtered_query_part'
    if any(part.get(field) for field in ('forbid_edge_reuse', 'edge_identity_predicates', 'post_expressions')):
        return 'relationship_identity_or_post_projection_constraints'
    if (part.get('distinct') is not False or part.get('group_by') or
            len(part.get('outputs', [])) != 1 or len(part.get('aggregates', [])) != 1 or
            not _count_star(part['outputs'][0]) or not _count_star(part['aggregates'][0])):
        return 'requires_one_global_count_star'
    if any(use.get('forbid_edge_reuse') or use.get('edge_identity_predicates')
           or use.get('post_expressions') for use in uses):
        return 'relationship_identity_or_post_projection_constraints'
    clauses, relationships, nodes = part.get('clauses', []), part.get('relationships', []), part.get('nodes', [])
    if not clauses or not relationships or any(c.get('optional') or c.get('predicates') for c in clauses):
        return 'requires_unfiltered_mandatory_match'
    if any(r.get('recursive') or r.get('lower_bound') != 1 or r.get('upper_bound') != 1
           or r.get('path_semantics') != 'WALK' or len(r.get('types', [])) != 1
           or type(r.get('directed')) is not bool for r in relationships):
        return 'requires_fixed_typed_independent_relationship_occurrences'
    if any(len(n.get('labels', [])) != 1 for n in nodes):
        return 'requires_single_typed_node_bindings'
    incident = {r[k] for r in relationships for k in ('source', 'destination')}
    if incident != set(range(len(nodes))):
        return 'isolated_or_invalid_node_occurrences'
    if len({r['binding'] for r in relationships}) != len(relationships):
        return 'repeated_relationship_binding'
    return None


def _edge_key(source, destination, types, directed):
    if not directed and source > destination:
        source, destination = destination, source
    return source, destination, tuple(types), directed


class _Budget:
    def __init__(self, states, usages):
        self.max_states, self.max_usages = states, usages
        self.states = self.usages = 0
        self.truncated = False

    def step(self):
        if self.states >= self.max_states or self.usages >= self.max_usages:
            self.truncated = True
            return False
        self.states += 1
        return True


def _matches(carrier, part, budget):
    """Inject source variables/edge occurrences, never database entity IDs."""
    query_nodes = {n['binding']: tuple(n['labels']) for n in part['nodes']}
    node_ids = [n['binding'] for n in part['nodes']]
    query_edges = defaultdict(list)
    for position, edge in enumerate(part['relationships']):
        query_edges[_edge_key(node_ids[edge['source']], node_ids[edge['destination']],
                             edge['types'], edge['directed'])].append(position)
    available_types = Counter((tuple(r['types']), r['directed']) for r in part['relationships'])
    needed_types = Counter((tuple(r['types']), r['directed']) for r in carrier['edges'])
    if any(amount > available_types[key] for key, amount in needed_types.items()):
        return
    domains = {uid: [other for other, labels in query_nodes.items() if tuple(expected) == labels]
               for uid, expected in carrier['nodes'].items()}
    if any(not values for values in domains.values()):
        return
    order = sorted(domains, key=lambda uid: (len(domains[uid]), uid))
    mapping, assigned = {}, set()

    def visit(position):
        if not budget.step():
            return
        partial = Counter(_edge_key(mapping[e['src']], mapping[e['dst']], e['types'], e['directed'])
                          for e in carrier['edges'] if e['src'] in mapping and e['dst'] in mapping)
        if any(amount > len(query_edges.get(key, [])) for key, amount in partial.items()):
            return
        if position < len(order):
            uid = order[position]
            for other in sorted(domains[uid]):
                if other in assigned:
                    continue
                mapping[uid] = other
                assigned.add(other)
                yield from visit(position + 1)
                assigned.remove(other)
                del mapping[uid]
            return
        groups = defaultdict(list)
        for edge in carrier['edges']:
            groups[_edge_key(mapping[edge['src']], mapping[edge['dst']], edge['types'], edge['directed'])].append(edge['uid'])
        ordered = sorted(groups)
        def choose_regions(group, selected):
            if group == len(ordered):
                yield selected
                return
            key = ordered[group]
            for region in itertools.combinations(query_edges[key], len(groups[key])):
                if not budget.step():
                    return
                yield from choose_regions(group + 1, selected + [region])
                if budget.truncated:
                    return

        for regions in choose_regions(0, []):
            if not budget.step():
                return
            covered = {position for region in regions for position in region}
            boundary = {node_ids[edge[k]] for position, edge in enumerate(part['relationships'])
                        if position not in covered for k in ('source', 'destination')}
            internal = set(mapping.values()) - {mapping[key] for key in carrier['keys']}
            if internal.intersection(boundary):
                continue
            bindings = {other: uid for uid, other in mapping.items()}
            for key, region in zip(ordered, regions):
                for uid, position in zip(sorted(groups[key]), region):
                    bindings[part['relationships'][position]['binding']] = uid
            yield dict(bindings=bindings, covered_relationships=sorted(covered))

    yield from visit(0)


def _signature(use):
    # Aggregate recovery is fixed by this pass's single COUNT(*) interface.
    reads = sorted((cid, tuple(sorted(read['bindings'].items())),
                    tuple(sorted(read['covered_relationships'])))
                   for cid, read in zip(use['candidate_ids'], use['reads']))
    return use['source'], tuple(reads)


def _usage(source, part, matches, candidates, aliases, carriers):
    covered = set().union(*(set(read['covered_relationships']) for _, read in matches))
    remaining = sorted(set(range(len(part['relationships']))) - covered)
    ids, reads = [], []
    for cid, match in matches:
        positions = [i for i, clause in enumerate(part['clauses'])
                     if set(clause['relationships']).intersection(match['covered_relationships'])]
        ids.append(cid)
        reads.append(dict(match, optional=False, clause=min(positions), match_predicates=[],
                          null_bindings=[], no_match_projections={}, carriers=carriers.get(cid, []),
                          columns={candidates[cid]['columns'][0]['structural_key']: 0}))
    quote = lambda text: '`' + text.replace('`', '``') + '`'
    patterns = []
    for position in remaining:
        edge = part['relationships'][position]
        left = quote(part['nodes'][edge['source']]['binding'])
        right = quote(part['nodes'][edge['destination']]['binding'])
        link = quote(edge['binding']) + ':' + quote(edge['types'][0])
        patterns.append(f'({left})-[{link}]' + ('->' if edge['directed'] else '-') + f'({right})')
    return dict(source=source, query_part_ref=source, scope='local', candidate_ids=ids,
                definitions=[candidates[cid]['definition_key'] for cid in ids], reads=reads,
                recoveries=[dict(aggregate=part['aggregates'][0], rule='R2a' if len(ids) == 1 else 'R7',
                                 reads=list(range(len(ids))),
                                 required_columns=[candidates[cid]['columns'][0]['structural_key'] for cid in ids])],
                remaining_relationships=remaining, remaining_pattern=patterns, remaining_filters=[],
                aliases=aliases, group_by=[], outputs=part['outputs'], distinct=False,
                singleton_empty_input=True, forbid_edge_reuse=False, edge_identity_predicates=[],
                post_expressions=[], requires_computation_sources=[],
                generation_proof=dict(rule=VERSION, relation_occurrences='injective_disjoint_WALK_regions',
                                      interface='all_residual_shared_variables_are_ordered_materialization_keys',
                                      count='guarded_SUM_of_product_of_COUNT_factors'))


def augment_count_reuse(enumeration, builds, *, schema=None, max_states=131072, max_added_usages=65536,
                        max_physical_views=None, max_read_uses=None):
    """Add proved COUNT usages, then recompute frequency as a query-set union."""
    if any(type(value) is not int or value < 0 for value in (max_states, max_added_usages)):
        raise ValueError('COUNT reuse limits must be nonnegative integers')
    out = copy.deepcopy(enumeration)
    checked = build_count_catalog(out if schema is None else
                                  dict(out, input=dict(out['input'], schema=schema)), builds)
    unsupported_materializations = {
        cid: dict(reason='unsupported_source_materialization',
                  detail='syntactic_self_loop_Fill_source_requires_scoped_binder_lineage',
                  source_query=carrier['source_query'], fill=carrier['fill'])
        for cid, carrier in checked.items()
        if any(edge['src'] == edge['dst'] for edge in carrier['edges'])}
    # The finite COUNT identity itself supports loops. The native FILL binder
    # currently rejects a repeated node name at both syntactic edge endpoints;
    # exclude that source shape without disallowing two variable bindings from
    # taking the same runtime vertex identity.
    checked = {cid: carrier for cid, carrier in checked.items() if cid not in unsupported_materializations}
    candidates = {candidate['id']: candidate for candidate in out['candidates']}
    by_query, by_source, carriers = defaultdict(list), defaultdict(list), {}
    for source, part in out.get('query_parts', {}).items():
        by_query[source.rsplit('/', 2)[0]].append((source, part))
    for use in out.get('uses', []):
        by_source[use['source']].append(use)
        for cid, read in zip(use['candidate_ids'], use['reads']):
            carriers.setdefault(cid, list(read.get('carriers', [])))
    for cid, carrier in checked.items():
        carriers.setdefault(cid, [position for position, descriptor in
                                  enumerate(out['input'].get('carriers', []))
                                  if descriptor.get('kind') == carrier['storage_kind']])
    declared_reads = out.get('input', {}).get('limits', {}).get('views', 4)
    if type(declared_reads) is not int or declared_reads < 0:
        raise ValueError('COUNT reuse declared read limit must be a nonnegative integer')
    maximum_reads = declared_reads if max_read_uses is None else max_read_uses
    maximum_physical = len(checked) if max_physical_views is None else max_physical_views
    if any(type(value) is not int or value < 0 for value in (maximum_reads, maximum_physical)):
        raise ValueError('COUNT reuse read and physical-view limits must be nonnegative integers')
    maximum_reads = min(maximum_reads, declared_reads)
    report = dict(version=VERSION, checked_count_candidates=len(checked),
                  unsupported_candidate_ids=sorted(set(candidates) - set(checked)),
                  unsupported_source_materializations=unsupported_materializations,
                  max_states_per_query=max_states, max_added_usages_per_query=max_added_usages,
                  max_index_reads_per_usage=maximum_reads,
                  max_distinct_views_per_usage=maximum_physical, queries=[],
                  prices_read=False, implicit_rewrite_searches=0, executes_queries=False)
    for query in sorted(out['input']['queries'], key=lambda row: row['id']):
        parts = by_query.get(query['id'], [])
        originals = [use for source, _ in parts for use in by_source[source]]
        excluded = _supported(query, parts, originals)
        if excluded:
            report['queries'].append(dict(query_id=query['id'], status='outside_supported_consumer_grammar', reason=excluded))
            continue
        source, part = parts[0]
        aliases = {node['binding']: node['binding'] for node in part['nodes']}
        for use in originals:
            aliases.update(use.get('aliases', {}))
        budget, matches = _Budget(max_states, max_added_usages), []
        for cid, carrier in sorted(checked.items()):
            for match in _matches(carrier, part, budget):
                matches.append((cid, match))
            if budget.truncated:
                break
        seen = {_signature(use) for use in originals}
        additions = []

        def compose(start, chosen, covered, physical):
            if len(chosen) >= maximum_reads:
                return
            if not budget.step():
                return
            for offset in range(start, len(matches)):
                cid, read = matches[offset]
                region = set(read['covered_relationships'])
                if covered.intersection(region) or len(physical | {cid}) > maximum_physical:
                    continue
                selected = chosen + [matches[offset]]
                use = _usage(source, part, selected, candidates, aliases, carriers)
                identity = _signature(use)
                if identity not in seen:
                    if budget.usages >= budget.max_usages:
                        budget.truncated = True
                        return
                    additions.append(use)
                    seen.add(identity)
                    budget.usages += 1
                compose(offset + 1, selected, covered | region, physical | {cid})
                if budget.truncated:
                    return

        compose(0, [], set(), set())
        out['uses'].extend(additions)
        report['queries'].append(dict(query_id=query['id'], status='bounded' if budget.truncated else 'complete_for_supported_grammar',
                                      matched_reads=len(matches), added_usages=len(additions),
                                      states=budget.states, truncated=budget.truncated))
    report['added_usages'] = sum(row.get('added_usages', 0) for row in report['queries'])
    report['fill_definitions_sha256'] = {
        cid: hashlib.sha256(carrier['fill'].encode()).hexdigest() for cid, carrier in sorted(checked.items())}
    out['cross_query_count_reuse'] = report
    if all('executions' in query and 'templates' in query for query in out['input']['queries']
           if query.get('role', 'workload') != 'computation_source'):
        annotate_workload(out)
        report['workload_annotation'] = 'recomputed_distinct_business_query_union'
    else:
        # Query-only generation may precede workload frequencies. Do not carry
        # forward stale counts or invent arrivals to price these new usages.
        out.pop('candidate_workload', None)
        out.pop('workload_summary', None)
        report['workload_annotation'] = 'unavailable_missing_workload_frequency'
    return out
