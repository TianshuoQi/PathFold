"""Render typed native carriers and explicit reads for proved index candidates.

Native FILL storage is a distinct physical backend from tuple rows. Presence
protocols retain the distinction between no materialized group, a stored NULL,
and a stored zero. Proved positive counts supply presence without another column.
This module only renders; execution equivalence is validated
by the benchmark runner on each complete query and parameter instance.
"""
import copy

if __package__:
    from .export_index_fill_document import render_candidate
else:
    from export_index_fill_document import render_candidate


BACKEND = "native_fill_with_explicit_identity_carriers_v6_complete_distinct_counts"


def physical_realization(original, primary_keys=None, *, constraints=None):
    """Select the actual native representation before rendering or pricing."""
    if __package__:
        from .index_native_functional_projection import functional_projection_realization
        from .index_native_endpoint_pairs import endpoint_pair_realization
        from .index_native_distinct_identity import distinct_identity_realization
        from .index_native_demand_counts import demand_count_realization
        from .index_native_recursive_path_cut import recursive_path_cut_realization
        from .index_native_prefix_identity import prefix_identity_realization
        from .index_native_full_distinct_count import prefer_full_distinct_count
    else:
        from index_native_functional_projection import functional_projection_realization
        from index_native_endpoint_pairs import endpoint_pair_realization
        from index_native_distinct_identity import distinct_identity_realization
        from index_native_demand_counts import demand_count_realization
        from index_native_recursive_path_cut import recursive_path_cut_realization
        from index_native_prefix_identity import prefix_identity_realization
        from index_native_full_distinct_count import prefer_full_distinct_count
    candidate, transform = functional_projection_realization(original, constraints)
    if transform is None:
        candidate, transform = endpoint_pair_realization(original, primary_keys)
    if transform is None:
        candidate, transform = distinct_identity_realization(original)
        candidate, transform = prefer_full_distinct_count(original, candidate, transform, constraints)
    if transform is None:
        candidate, transform = demand_count_realization(original)
    if transform is None:
        candidate, transform = recursive_path_cut_realization(original)
        candidate, transform = prefer_full_distinct_count(original, candidate, transform, constraints)
    if transform is None:
        candidate, transform = prefix_identity_realization(original)
    if transform is not None:
        transform = copy.deepcopy(transform)
        transform.setdefault('logical_keys', list(original['keys']))
        transform.setdefault('logical_columns', copy.deepcopy(original['columns']))
        transform.setdefault('logical_storage', copy.deepcopy(original['storage']))
        transform.setdefault('source_cardinality', 'requires_physical_source_estimate')
        if candidate['definition_key'] == original['definition_key']:
            candidate['definition_key'] += '|physical:' + transform['kind']
        candidate['physical_definition_key'] = candidate['definition_key']
        candidate['native_physical_realization'] = transform
        candidate['enumerated_definition_key'] = original['definition_key']
    return candidate, transform


def physical_source_enumeration(enumeration, *, constraints=None):
    """Keep raw IDs while planning each physical materialization's own source."""
    if constraints is None:
        constraints = enumeration.get('input', {}).get('constraints', {})
    return dict(enumeration, candidates=[physical_realization(candidate, constraints=constraints)[0]
                                       for candidate in enumeration['candidates']])


def native_realizations(enumeration, primary_keys, *, compact_presence=True, constraints=None):
    if constraints is None:
        constraints = enumeration.get('input', {}).get('constraints', {})
    primary_keys = {label: value[0] if isinstance(value, (tuple, list)) else value
                    for label, value in primary_keys.items()}
    out = dict(enumeration)
    candidates, accesses, builds, mapping, definitions, rejected = [], {}, {}, {}, {}, {}
    transforms = {}
    for original in enumeration["candidates"]:
        conversion_error = None
        try:
            candidate, transform = physical_realization(original, primary_keys, constraints=constraints)
        except (KeyError, ValueError, TypeError) as error:
            candidate, transform, conversion_error = copy.deepcopy(original), None, str(error)
        if transform is not None:
            transforms[original['id']] = transform
        identifier = original["id"] + "-native"
        candidate.update(id=identifier, enumerated_candidate_id=original["id"],
                         enumerated_storage=copy.deepcopy(original["storage"]))
        candidate["definition_key"] += "|runtime:" + BACKEND
        candidate["storage"]["physical_access_context"] = BACKEND
        if not compact_presence:
            candidate['storage']['presence_encoding'] = 'boolean'
        mapping[original["id"]] = identifier
        definitions[original["definition_key"]] = candidate["definition_key"]
        candidates.append(candidate)
        try:
            if conversion_error is not None:
                raise ValueError(conversion_error)
            branches = render_candidate(candidate, primary_keys)
            properties = {tuple(branch["value_columns"]) for branch in branches}
            presence = {branch["presence_column"] for branch in branches}
            if len(properties) != 1 or len(presence) != 1:
                raise ValueError("Typed native branches disagree on property layout")
            accesses[identifier] = {
                "native_kind": candidate["storage"]["kind"],
                "physical_access_context": BACKEND,
                "value_properties": list(next(iter(properties))),
                "presence_property": next(iter(presence)),
                "presence_count_property": branches[0]['presence_count_column'],
                "presence_proof": branches[0]['presence_proof'],
                "relationship_types": sorted({branch["target"] for branch in branches}),
            }
            if candidate.get('kind') == 4 and len(candidate['keys']) == 1:
                # A stored destination ID restores a graph object only in its
                # proved typed primary-key domain, never across a union of
                # labels that may reuse the same scalar key values.
                columns = candidate['columns']
                nodes = {node['binding']: node for node in candidate['nodes']}
                identities = []
                for i, column in enumerate(columns):
                    expression = column.get('expression', {})
                    target = expression.get('binding')
                    labels = nodes.get(target, {}).get('labels', [])
                    if (column.get('kind') != 5 or expression.get('kind') != 2 or
                            expression.get('nullable') is not False or len(labels) != 1 or
                            target in candidate['keys'] or primary_keys.get(labels[0]) != expression.get('name') or
                            any(identity['binding'] == target for identity in identities)):
                        raise ValueError('Destination-ID native access needs its singleton typed catalog primary key')
                    identities.append({'binding': target, 'label': labels[0],
                                       'property': expression['name'], 'value_column': i})
                if not identities:
                    raise ValueError('Destination-ID mapping needs an identity column')
                if len(identities) == 1:
                    accesses[identifier]['destination_identity'] = identities[0]
                else:
                    accesses[identifier]['destination_identities'] = identities
            commands = []
            seen_schema = set()
            for branch in branches:
                for ddl in branch["ddl"]:
                    if ddl not in seen_schema:
                        commands.append(ddl)
                        seen_schema.add(ddl)
                commands.append(branch["fill"])
            builds[identifier] = {"commands": commands, "branches": branches,
                                  "physical_access_context": BACKEND}
            if transform is not None:
                accesses[identifier]['native_physical_realization'] = copy.deepcopy(transform)
                builds[identifier]['native_physical_realization'] = copy.deepcopy(transform)
        except (KeyError, ValueError, TypeError) as error:
            accesses.pop(identifier, None)
            rejected[identifier] = str(error)
    out["candidates"] = candidates
    out["uses"] = []
    usage_inputs, expanded_uses, failed_expansions = [], 0, 0
    for original_index, original in enumerate(enumeration.get("uses", [])):
        if any(transforms.get(cid, {}).get('kind') == 'complete_demand_body_count_v1'
               for cid in original['candidate_ids']):
            try:
                if __package__:
                    from .index_native_demand_counts import rewrite_demand_count_uses
                else:
                    from index_native_demand_counts import rewrite_demand_count_uses
                alternatives = rewrite_demand_count_uses(original, transforms,
                    enumeration.get('query_parts', {}), original_index)
                usage_inputs.extend(alternatives)
                expanded_uses += len(alternatives) - 1
            except (KeyError, ValueError, TypeError) as error:
                use = copy.deepcopy(original)
                use['native_lowering_error'] = str(error)
                usage_inputs.append(use)
                failed_expansions += 1
        else:
            usage_inputs.append(original)
    for original in usage_inputs:
        use = copy.deepcopy(original)
        for candidate_id in dict.fromkeys(original['candidate_ids']):
            transform = transforms.get(candidate_id)
            if transform is None or transform['kind'] in ('complete_demand_body_count_v1',
                                                          'declared_functional_projection_v1',
                                                          'complete_distinct_count_partition_v1'):
                continue
            try:
                if transform['kind'] in ('recursive_endpoint_pair_set_v1', 'fixed_endpoint_pair_bag_v1',
                                         'fixed_endpoint_partial_bag_v1', 'fixed_pair_projection_residual_v1',
                                         'recursive_pair_projection_residual_v1'):
                    if __package__:
                        from .index_native_endpoint_pairs import rewrite_endpoint_pair_use
                    else:
                        from index_native_endpoint_pairs import rewrite_endpoint_pair_use
                    use = rewrite_endpoint_pair_use(use, candidate_id, transform,
                        enumeration.get('query_parts', {}),
                        {query['id']: query['cypher'] for query in enumeration.get('input', {}).get('queries', [])})
                elif transform['kind'] == 'distinct_node_recursive_path_cut_v1':
                    if __package__:
                        from .index_native_recursive_path_cut import rewrite_recursive_path_cut_use
                    else:
                        from index_native_recursive_path_cut import rewrite_recursive_path_cut_use
                    use = rewrite_recursive_path_cut_use(use, candidate_id, transform,
                                                          enumeration.get('query_parts', {}))
                elif transform['kind'] == 'prefix_first_match_identity_bag_v1':
                    if __package__:
                        from .index_native_prefix_identity import rewrite_prefix_identity_use
                    else:
                        from index_native_prefix_identity import rewrite_prefix_identity_use
                    use = rewrite_prefix_identity_use(use, candidate_id, transform,
                                                      enumeration.get('query_parts', {}))
                else:
                    if __package__:
                        from .index_native_distinct_identity import rewrite_distinct_identity_use
                    else:
                        from index_native_distinct_identity import rewrite_distinct_identity_use
                    use = rewrite_distinct_identity_use(
                        use, candidate_id, transform, enumeration.get('query_parts', {}))
            except (KeyError, ValueError, TypeError) as error:
                # Preserve the raw candidate and Usage denominator. A failed
                # physical lowering is visible and cannot render a stale read.
                use['native_lowering_error'] = str(error)
        use["candidate_ids"] = [mapping[cid] for cid in original["candidate_ids"]]
        use["definitions"] = [definitions[key] for key in original["definitions"]]
        if (use.get('scope', 'local') == 'local' and
                (len(use.get('reads', [])) == 1 or use.get('demand_domain_read'))
                and use['reads'][0].get('optional') and use.get('recoveries')):
            prefix, part = use['source'].rsplit('/', 1)
            use['grouping_context'] = {
                'constraints': ({} if use.get('native_demand_count_summary') else
                                enumeration.get('input', {}).get('constraints', {})),
                'previous_part': enumeration.get('query_parts', {}).get(prefix + '/' + str(int(part) - 1), {}),
                'previous_parts': [enumeration.get('query_parts', {}).get(prefix + '/' + str(i), {})
                                   for i in range(int(part))]}
        out["uses"].append(use)
    if any(proof['kind'] == 'complete_demand_body_count_v1' for proof in transforms.values()):
        out['native_usage_lowering'] = dict(original_uses=len(enumeration.get('uses', [])),
            physical_uses=len(out['uses']), additional_independent_alternatives=expanded_uses,
            failed_original_uses=failed_expansions, original_candidates_preserved=True)
    out.pop("candidate_workload", None)
    return out, accesses, builds, rejected
