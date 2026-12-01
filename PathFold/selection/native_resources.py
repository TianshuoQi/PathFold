"""Physical native-catalog capacity, independent of view storage prices.

Physical Schema uses uint8_t labels and a uint8_t allocation frontier. A
frontier of 256 wraps, so 255 allocated labels (IDs 0..254) is the effective
limit. Deleted labels still occupy frontier slots. Compiler-only hypothetical
catalogs may be larger; every deployed selection must satisfy this resource.
"""
import copy
import hashlib
import json

from myscripts.rewrite_index_query import tokens


VERSION = 'native_rel_label_frontier_capacity_v1'
RESOURCE = 'native_edge_labels'
MAXIMUM_EDGE_LABEL_FRONTIER = 255


def _integer(value, name):
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(name + ' must be a nonnegative integer')
    return value


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True,
        separators=(',', ':')).encode()).hexdigest()


def _created_relation(command):
    """Read one renderer DDL, without matching keywords inside quoted names."""
    lexemes = tokens(command)
    if any(token['text'] == ';' and token['depth'] == 0
           for token in lexemes[:-1]):
        raise ValueError('Native resource accounting requires one statement per command')
    words = [token['text'].upper() for token in lexemes]
    if not words or words[0] != 'CREATE':
        return None
    if words[:3] != ['CREATE', 'REL', 'TABLE']:
        raise ValueError('Native resource accounting only supports CREATE REL TABLE DDL')
    position = 6 if words[3:6] == ['IF', 'NOT', 'EXISTS'] else 3
    if len(lexemes) <= position or lexemes[position]['kind'] not in ('word', 'quoted'):
        raise ValueError('Native CREATE REL TABLE has no explicit target')
    target = lexemes[position]
    return target['normalized'][1] if target['text'].startswith('`') else target['text']


def native_resource_contract(schema, builds, *, edge_label_frontier=None):
    """Count new relation labels from exact native commands and typed branches.

    The frontier must be captured from the physical Schema, either explicitly
    or in schema.native_label_capacity. Live type IDs alone cannot reveal a
    deleted highest label and are deliberately not used to infer the frontier.
    Each new target belongs to exactly one candidate so additive resources are
    exact, including multi-table typed branches and shared build dependencies.
    """
    capacity = schema.get('native_label_capacity', {})
    if not isinstance(capacity, dict):
        raise ValueError('Physical native_label_capacity evidence must be an object')
    embedded = capacity.get('edge_label_frontier')
    if edge_label_frontier is None:
        edge_label_frontier = embedded
    elif embedded is not None and edge_label_frontier != embedded:
        raise ValueError('Explicit native edge label frontier disagrees with source evidence')
    frontier = _integer(edge_label_frontier, 'Physical edge_label_frontier evidence')
    if frontier > MAXIMUM_EDGE_LABEL_FRONTIER:
        raise ValueError('Physical edge_label_frontier exceeds the uint8 frontier capacity')
    if ('maximum_edge_label_frontier' in capacity and
            capacity['maximum_edge_label_frontier'] != MAXIMUM_EDGE_LABEL_FRONTIER):
        raise ValueError('Physical label capacity differs from this native resource contract')
    if 'label_bits' in capacity and capacity['label_bits'] != 8:
        raise ValueError('Physical label width differs from this native resource contract')
    edges = schema['schema'].get('edge_types', [])
    existing = set()
    ids = set()
    for edge in edges:
        name, label = edge['type_name'], edge['type_id']
        # Schema's YAML serializer emits decimal strings; JSON fixtures can
        # carry integer IDs. This conversion never applies to resource inputs.
        if isinstance(label, str) and label.isdecimal():
            label = int(label)
        label = _integer(label, 'Source edge type_id')
        if not isinstance(name, str) or not name or name in existing or label in ids:
            raise ValueError('Source edge labels and type IDs must be unique')
        if label >= frontier:
            raise ValueError('Live source edge label is outside the physical frontier')
        existing.add(name)
        ids.add(label)
    if 'active_edge_labels' in capacity:
        active = _integer(capacity['active_edge_labels'], 'Physical active edge label count')
        if active != len(existing):
            raise ValueError('Physical active edge label count differs from source schema')
    if not isinstance(builds, dict):
        raise ValueError('Native builds must be keyed by candidate ID')
    resources, targets, owners = {}, {}, {}
    for cid, build in sorted(builds.items()):
        if not isinstance(cid, str) or not cid:
            raise ValueError('Native build candidate IDs must be nonempty strings')
        commands = build['commands']
        declared = set()
        for branch in build['branches']:
            for command in branch['ddl']:
                target = _created_relation(command)
                if target is not None:
                    if target != branch['target']:
                        raise ValueError('Native branch target differs from its CREATE REL TABLE')
                    declared.add(target)
        created = {target for command in commands
                   if (target := _created_relation(command)) is not None}
        if created != declared:
            raise ValueError('Native build commands and typed branch relation targets disagree')
        new = sorted(created - existing)
        for target in new:
            if target in owners:
                raise ValueError('New native relation target is shared by multiple candidates: ' + target)
            owners[target] = cid
        resources[cid] = {RESOURCE: len(new)}
        targets[cid] = new
    return dict(version=VERSION,
        resource_limits={RESOURCE: MAXIMUM_EDGE_LABEL_FRONTIER - frontier},
        candidate_resources=resources,
        evidence=dict(resource=RESOURCE, physical_label_type='uint8_t',
            maximum_edge_label_frontier=MAXIMUM_EDGE_LABEL_FRONTIER,
            source_edge_label_frontier=frontier, source_active_edge_labels=len(existing),
            source_unavailable_or_deleted_slots=frontier - len(existing),
            source_schema_sha256=_digest(schema), native_builds_sha256=_digest(builds),
            candidate_new_relation_targets=targets,
            policy='sum_distinct_new_relation_targets_per_candidate; shared_dependencies_counted_once',
            frontier_policy='explicit_physical_schema_frontier; deleted_slots_not_reclaimed',
            uses_storage_prices=False, uses_runtime_measurements=False))


def apply_native_resources(problem, schema, builds, *, edge_label_frontier=None):
    """Return a new priced problem with exact native resource constraints."""
    identifiers = [candidate['id'] for candidate in problem['candidates']]
    if len(set(identifiers)) != len(identifiers) or any(cid not in builds for cid in identifiers):
        raise ValueError('Each problem candidate requires exactly one native build')
    contract = native_resource_contract(schema, {cid: builds[cid] for cid in identifiers},
                                         edge_label_frontier=edge_label_frontier)
    result = copy.deepcopy(problem)
    limits = result.setdefault('resource_limits', {})
    limit = contract['resource_limits'][RESOURCE]
    if RESOURCE in limits and limits[RESOURCE] != limit:
        raise ValueError('Existing native edge resource limit differs from physical source')
    limits[RESOURCE] = limit
    for candidate in result['candidates']:
        resources = candidate.setdefault('resources', {})
        expected = contract['candidate_resources'][candidate['id']][RESOURCE]
        if RESOURCE in resources and resources[RESOURCE] != expected:
            raise ValueError('Existing native candidate resource differs from build commands')
        resources[RESOURCE] = expected
    result.setdefault('resource_provenance', {})[RESOURCE] = dict(
        version=VERSION, **contract['evidence'])
    return result


def validate_native_resources(selected, schema, builds, *, edge_label_frontier=None):
    """Recount exact deployment DDL against the current physical frontier.

    Run before any selected CREATE/FILL command. An over-capacity selection is
    an error, never repaired by dropping candidates or truncating their DDL.
    """
    if len(set(selected)) != len(selected) or any(cid not in builds for cid in selected):
        raise ValueError('Selected native candidates must be unique and have build commands')
    contract = native_resource_contract(schema, {cid: builds[cid] for cid in selected},
                                         edge_label_frontier=edge_label_frontier)
    used = sum(row[RESOURCE] for row in contract['candidate_resources'].values())
    limit = contract['resource_limits'][RESOURCE]
    if used > limit:
        raise ValueError('Native edge label capacity exceeded before deployment: '
                         + str(used) + ' new labels require more than ' + str(limit) + ' available slots')
    return dict(version=VERSION, feasible=True, selected=list(selected),
        resource_limits=contract['resource_limits'], resource_usage={RESOURCE: used},
        projected_edge_label_frontier=contract['evidence']['source_edge_label_frontier'] + used,
        evidence=contract['evidence'])
