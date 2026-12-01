"""Cross-query COUNT reuse preserves bags, typed keys and arrival unions."""
import copy
import itertools
import unittest
from collections import Counter

from myscripts.index_cross_query_count_reuse import augment_count_reuse
from selection.count_graph_semantics import build_count_catalog
from selection.coverage import summarize_coverage


COUNT = dict(kind=5, binding='', name='COUNT', cypher='COUNT(*)', type='INT64',
             children=[], distinct=False, nullable=True)


def fixture(nodes, edges, keys, queries):
    """Build actual parseable DDL/FILL, plus independent bound query graphs."""
    def body(ns, es):
        return '\n'.join(f'MATCH (`{a}`:`{ns[a]}`)-[`e{i}`:`{label}`]'
                         + ('->' if directed else '-') + f'(`{b}`:`{ns[b]}`)'
                         for i, (a, b, label, directed) in enumerate(es))
    kind = 'vertex' if len(keys) == 1 else 'derived_edge'
    target, prop = (nodes[keys[0]] if len(keys) == 1 else 'COUNT_PAIR'), 'stored_count'
    ddl = (f'ALTER TABLE `{target}` ADD IF NOT EXISTS `{prop}` INT64 DEFAULT 0;'
           if kind == 'vertex' else
           f'CREATE REL TABLE IF NOT EXISTS `{target}`(FROM `{nodes[keys[0]]}` TO `{nodes[keys[1]]}`, `{prop}` INT64);')
    source = body(nodes, edges)
    fill = (f'FILL `{target}`(' + (f'`{prop}`' if kind == 'vertex' else '') + ') FROM (' + source
            + ' RETURN ' + ', '.join(f'`{key}`.`id`' for key in keys) + ', COUNT(*));')
    candidate = dict(id='C', definition_key='definition:C', kind=1, predicates=[], keys=keys,
        columns=[dict(kind=1, distinct=False, structural_key='count_star', type='INT64')],
        storage=dict(kind=kind, unique_key=True, covers_all_keys=True, preserves_group_presence=True,
                     preserves_null=True, scalar_types=['INT64']),
        nodes=[dict(binding=name, labels=[label]) for name, label in nodes.items()],
        source_query=source + ' RETURN ' + ', '.join(f'`{key}` AS key_{i}' for i, key in enumerate(keys))
                     + ', COUNT(*) AS value_0',
        validation=dict(source_binding='passed', semantic_proof='rule_checked_under_declared_contracts'))
    branch = dict(ddl=[ddl], endpoint_encoding='primary_keys', fill=fill, labels=[nodes[key] for key in keys],
                  presence_column=None, presence_count_column=prop if kind == 'vertex' else None,
                  target=target, value_columns=[prop])
    builds = {'C': dict(branches=[branch], commands=[ddl, fill])}
    parts, inputs = {}, []
    labels = set(nodes.values())
    for qid, ns, es, frequency in queries:
        labels.update(ns.values())
        names = list(ns)
        relationships = [dict(binding=f'e{i}', source=names.index(a), destination=names.index(b),
            types=[label], directed=directed, lower_bound=1, upper_bound=1, recursive=False,
            path_semantics='WALK', match_group=i) for i, (a, b, label, directed) in enumerate(es)]
        parts[qid + '/0/0'] = dict(input_bindings=[], unsupported_reason='', distinct=False, group_by=[],
            outputs=[copy.deepcopy(COUNT)], aggregates=[copy.deepcopy(COUNT)], predicates=[],
            nodes=[dict(binding=name, labels=[label], primary_key='id', primary_key_type='INT64')
                   for name, label in ns.items()], relationships=relationships,
            clauses=[dict(optional=False, predicates=[], relationships=[i], nodes=[r['source'], r['destination']],
                          position=i) for i, r in enumerate(relationships)])
        inputs.append(dict(id=qid, cypher=body(ns, es) + ' RETURN COUNT(*) AS count',
                           executions=[dict(count=frequency)], templates=[qid], role='workload', parameter_types={}))
    enumeration = dict(input=dict(schema=dict(schema=dict(vertex_types=[
        dict(type_name=label, primary_keys=['id']) for label in sorted(labels)])), queries=inputs,
        carriers=[dict(kind='vertex'), dict(kind='derived_edge')], limits=dict(views=2)),
        candidates=[candidate], uses=[], query_parts=parts,
        coverage=[dict(source=source) for source in parts])
    return enumeration, builds


def assignments(nodes, vertices):
    names = list(nodes)
    for row in itertools.product(*(vertices.get(nodes[name], []) for name in names)):
        yield dict(zip(names, row))


def edge_multiplicity(a, b, label, directed, edges):
    return sum(t == label and ((src == a and dst == b) +
                               (not directed and src == b and dst == a))
               for src, dst, t in edges)


def count_bag(nodes, pattern, vertices, edges, keys=()):
    groups = Counter()
    for binding in assignments(nodes, vertices):
        weight = 1
        for a, b, label, directed in pattern:
            weight *= edge_multiplicity(binding[a], binding[b], label, directed, edges)
        if weight:
            groups[tuple(binding[key] for key in keys)] += weight
    return groups


def evaluate_use(use, part, carrier, vertices, edges):
    """Independent finite bag evaluation; no generated query text is executed."""
    source_pattern = [(e['src'], e['dst'], e['types'][0], e['directed']) for e in carrier['edges']]
    groups = count_bag({key: value[0] for key, value in carrier['nodes'].items()}, source_pattern,
                       vertices, edges, carrier['keys'])
    node_ids = [node['binding'] for node in part['nodes']]
    residual = [part['relationships'][position] for position in use['remaining_relationships']]
    live = {node_ids[r[key]] for r in residual for key in ('source', 'destination')}
    interfaces = []
    for read in use['reads']:
        reverse = {canonical: original for original, canonical in read['bindings'].items()}
        interface = [reverse[key] for key in carrier['keys']]
        interfaces.append(interface)
        live.update(interface)
    nodes = {node['binding']: node['labels'][0] for node in part['nodes'] if node['binding'] in live}
    total = 0
    for binding in assignments(nodes, vertices):
        weight = 1
        for interface in interfaces:
            weight *= groups[tuple(binding[name] for name in interface)]
        for edge in residual:
            weight *= edge_multiplicity(binding[node_ids[edge['source']]], binding[node_ids[edge['destination']]],
                                        edge['types'][0], edge['directed'], edges)
        total += weight
    return total


class CrossQueryCountReuseTests(unittest.TestCase):
    def test_new_consumer_and_repeated_reads_count_each_business_query_once(self):
        enumeration, builds = fixture({'n': 'P', 'm': 'M'}, [('n', 'm', 'R', True)], ['n'], [
            ('short', {'p': 'P', 'm': 'M'}, [('p', 'm', 'R', True)], 7),
            ('repeated', {'p': 'P', 'x': 'M', 'y': 'M'}, [('p', 'x', 'R', True), ('p', 'y', 'R', True)], 11)])
        original = copy.deepcopy(enumeration)
        out = augment_count_reuse(enumeration, builds)
        repeated = [use for use in out['uses'] if use['source'].startswith('repeated/')]
        self.assertEqual(sorted(len(use['reads']) for use in repeated), [1, 1, 2])
        self.assertTrue(all(set(use['candidate_ids']) == {'C'} for use in repeated))
        self.assertEqual(out['candidate_workload'][0]['execution_count'], 18)
        self.assertEqual(out['candidate_workload'][0]['query_ids'], ['repeated', 'short'])
        self.assertEqual(enumeration, original)
        again = augment_count_reuse(out, builds)
        self.assertEqual(len(again['uses']), len(out['uses']))
        self.assertEqual(again['cross_query_count_reuse']['added_usages'], 0)
        self.assertEqual(again['candidate_workload'], out['candidate_workload'])

    def test_bag_identity_for_repeated_edges_parallel_entities_and_equal_node_values(self):
        for directed in (False, True):
            enumeration, builds = fixture({'a': 'P', 'b': 'P'}, [('a', 'b', 'R', directed)], ['a', 'b'], [
                ('twice', {'x': 'P', 'y': 'P'}, [('x', 'y', 'R', directed), ('x', 'y', 'R', directed)], 1)])
            out = augment_count_reuse(enumeration, builds)
            carrier = build_count_catalog(out, builds)['C']
            part = out['query_parts']['twice/0/0']
            self.assertTrue(any(len(use['reads']) == 2 for use in out['uses']))
            hosts = [({}, []), ({'P': [0, 1]}, []), ({'P': [0]}, [(0, 0, 'R')] * 2),
                     ({'P': [0, 1]}, [(0, 1, 'R')] * 2 + [(1, 0, 'R'), (0, 0, 'R')])]
            for vertices, edges in hosts:
                original = count_bag({'x': 'P', 'y': 'P'}, [('x', 'y', 'R', directed)] * 2,
                                     vertices, edges)[()]
                for use in out['uses']:
                    self.assertEqual(evaluate_use(use, part, carrier, vertices, edges), original,
                                     (directed, vertices, edges, use))

    def test_internal_shared_variable_must_be_preserved_as_a_key(self):
        enumeration, builds = fixture({'a': 'P', 'b': 'M'}, [('a', 'b', 'R', True)], ['a'], [
            ('unsafe', {'p': 'P', 'm': 'M', 'z': 'Z'}, [('p', 'm', 'R', True), ('m', 'z', 'S', True)], 1),
            ('safe', {'p': 'P', 'm': 'M', 'z': 'Z'}, [('p', 'm', 'R', True), ('p', 'z', 'S', True)], 1)])
        out = augment_count_reuse(enumeration, builds)
        self.assertFalse(any(use['source'].startswith('unsafe/') for use in out['uses']))
        safe = next(use for use in out['uses'] if use['source'].startswith('safe/'))
        self.assertEqual(safe['remaining_relationships'], [1])
        self.assertEqual(len(safe['remaining_pattern']), 1)

    def test_directed_keys_are_ordered_and_wrong_fill_is_never_used(self):
        enumeration, builds = fixture({'a': 'P', 'b': 'M'}, [('a', 'b', 'R', True)], ['a', 'b'], [
            ('forward', {'x': 'P', 'y': 'M'}, [('x', 'y', 'R', True)], 1),
            ('reverse', {'x': 'P', 'y': 'M'}, [('y', 'x', 'R', True)], 1)])
        out = augment_count_reuse(enumeration, builds)
        self.assertEqual({use['source'] for use in out['uses']}, {'forward/0/0'})
        bad = copy.deepcopy(builds)
        branch = bad['C']['branches'][0]
        branch['fill'] = branch['fill'].replace('`a`.`id`, `b`.`id`', '`b`.`id`, `a`.`id`')
        bad['C']['commands'][-1] = branch['fill']
        rejected = augment_count_reuse(enumeration, bad)
        self.assertEqual(rejected['uses'], [])
        self.assertEqual(rejected['cross_query_count_reuse']['unsupported_candidate_ids'], ['C'])

    def test_source_edge_occurrences_cannot_collapse_into_one_query_occurrence(self):
        enumeration, builds = fixture({'a': 'P', 'b': 'M'}, [('a', 'b', 'R', True)] * 2, ['a'], [
            ('single', {'x': 'P', 'y': 'M'}, [('x', 'y', 'R', True)], 1),
            ('double', {'x': 'P', 'y': 'M'}, [('x', 'y', 'R', True)] * 2, 1)])
        out = augment_count_reuse(enumeration, builds)
        self.assertEqual({use['source'] for use in out['uses']}, {'double/0/0'})
        self.assertEqual(out['uses'][0]['reads'][0]['covered_relationships'], [0, 1])

    def test_syntactic_loop_source_is_reported_as_unsupported_native_materialization(self):
        enumeration, builds = fixture({'a': 'P'}, [('a', 'a', 'R', False)], ['a'], [
            ('loop', {'x': 'P'}, [('x', 'x', 'R', False)], 1),
            ('not_loop', {'x': 'P', 'y': 'P'}, [('x', 'y', 'R', False)], 1)])
        out = augment_count_reuse(enumeration, builds)
        self.assertEqual(out['uses'], [])
        rejected = out['cross_query_count_reuse']['unsupported_source_materializations']['C']
        self.assertEqual(rejected['reason'], 'unsupported_source_materialization')
        self.assertEqual(rejected['fill'], builds['C']['branches'][0]['fill'])
        # This is a native materialization limitation, not a failure of the
        # finite COUNT identity or a ban on runtime-equal vertex variables.
        self.assertIn('C', build_count_catalog(out, builds))

    def test_unsupported_consumer_conditions_are_reported_and_not_guessed(self):
        original, builds = fixture({'a': 'P', 'b': 'M'}, [('a', 'b', 'R', True)], ['a'], [
            ('q', {'x': 'P', 'y': 'M'}, [('x', 'y', 'R', True)], 1)])
        for name in ('optional', 'predicate', 'parameter', 'distinct', 'trail', 'forbid_edge_reuse',
                     'edge_identity_predicates', 'post_expressions'):
            enumeration = copy.deepcopy(original)
            part = enumeration['query_parts']['q/0/0']
            if name == 'optional': part['clauses'][0]['optional'] = True
            elif name == 'predicate': part['predicates'] = [{'kind': 'comparison'}]
            elif name == 'parameter': enumeration['input']['queries'][0]['parameter_types'] = {'n': 'INT64'}
            elif name == 'distinct': part['outputs'][0]['distinct'] = True
            elif name == 'trail': part['relationships'][0]['path_semantics'] = 'TRAIL'
            else: part[name] = True
            with self.subTest(name=name):
                out = augment_count_reuse(enumeration, builds)
                self.assertEqual(out['uses'], [])
                self.assertEqual(out['cross_query_count_reuse']['queries'][0]['status'],
                                 'outside_supported_consumer_grammar')

    def test_work_bound_and_missing_arrivals_do_not_claim_complete_or_invent_frequency(self):
        enumeration, builds = fixture({'a': 'P', 'b': 'M'}, [('a', 'b', 'R', True)], ['a'], [
            ('q', {'x': 'P', 'y': 'M'}, [('x', 'y', 'R', True)], 7)])
        bounded = augment_count_reuse(enumeration, builds, max_states=0)
        self.assertEqual(bounded['uses'], [])
        self.assertTrue(bounded['cross_query_count_reuse']['queries'][0]['truncated'])
        enumeration['input']['queries'][0].pop('executions')
        unknown = augment_count_reuse(enumeration, builds)
        self.assertNotIn('candidate_workload', unknown)
        self.assertEqual(unknown['cross_query_count_reuse']['workload_annotation'],
                         'unavailable_missing_workload_frequency')

    def test_computation_source_provenance_adds_no_arrivals(self):
        enumeration, builds = fixture({'a': 'P', 'b': 'M'}, [('a', 'b', 'R', True)], ['a'], [
            ('q', {'x': 'P', 'y': 'M'}, [('x', 'y', 'R', True)], 7),
            ('source', {'x': 'P', 'y': 'M'}, [('x', 'y', 'R', True)], 0)])
        source = enumeration['input']['queries'][1]
        source.update(role='computation_source', executions=[], workload_query_ids=['q'])
        out = augment_count_reuse(enumeration, builds)
        self.assertEqual({use['source'] for use in out['uses']}, {'q/0/0'})
        self.assertEqual(out['candidate_workload'][0]['execution_count'], 7)
        self.assertEqual(out['workload_summary']['execution_count'], 7)

    def test_large_occurrence_choice_is_lazy_and_stops_at_work_budget(self):
        enumeration, builds = fixture({'a': 'P', 'b': 'M'}, [('a', 'b', 'R', True)] * 25, ['a'], [
            ('q', {'x': 'P', 'y': 'M'}, [('x', 'y', 'R', True)] * 50, 1)])
        out = augment_count_reuse(enumeration, builds, max_states=32)
        report = out['cross_query_count_reuse']['queries'][0]
        self.assertTrue(report['truncated'])
        self.assertLessEqual(report['states'], 32)

    def test_read_cap_is_separate_from_distinct_physical_index_cap(self):
        enumeration, builds = fixture({'n': 'P', 'm': 'M'}, [('n', 'm', 'R', True)], ['n'], [
            ('q', {'p': 'P', 'x': 'M', 'y': 'M', 'z': 'M'},
             [('p', 'x', 'R', True), ('p', 'y', 'R', True), ('p', 'z', 'R', True)], 1)])
        # One physical carrier can occur three times, but the declared source
        # search permits only two reads. A physical cap of one must not reduce
        # that read cap, nor allow an unbounded number of repeated reads.
        out = augment_count_reuse(enumeration, builds, max_physical_views=1)
        self.assertEqual(max(len(use['reads']) for use in out['uses']), 2)
        self.assertEqual(out['cross_query_count_reuse']['max_index_reads_per_usage'], 2)
        self.assertEqual(out['cross_query_count_reuse']['max_distinct_views_per_usage'], 1)
        out = augment_count_reuse(enumeration, builds, max_read_uses=3, max_physical_views=1)
        self.assertEqual(max(len(use['reads']) for use in out['uses']), 2)
        enumeration['input']['limits']['views'] = 3
        out = augment_count_reuse(enumeration, builds, max_read_uses=3, max_physical_views=1)
        self.assertEqual(max(len(use['reads']) for use in out['uses']), 3)
        for options in ({'max_read_uses': 0}, {'max_physical_views': 0}):
            with self.subTest(options=options):
                self.assertEqual(augment_count_reuse(enumeration, builds, **options)['uses'], [])

    def test_bounded_closure_downgrades_original_complete_search_and_final_problem(self):
        from selection.estimate import priced_problem
        from selection.optimizer import optimize
        enumeration, builds = fixture({'n': 'P', 'm': 'M'}, [('n', 'm', 'R', True)], ['n'], [
            ('q', {'p': 'P', 'x': 'M'}, [('p', 'x', 'R', True)], 1)])
        enumeration['query_search'] = [dict(query='q', truncated=False, steps=1)]
        prepared = dict(jobs=[], pending_plans=[], missing_baselines={},
                        queries={'q': dict(generation_complete=True, truncated=False)})
        for states in (0, 1):
            with self.subTest(states=states):
                out = augment_count_reuse(enumeration, builds, max_states=states)
                layers = summarize_coverage(out, prepared, cost_coverage={'complete': True})
                self.assertFalse(layers['candidate_generation']['complete'])
                self.assertTrue(layers['coverage_summary']['truncated'])
                # prepare_joint_jobs persists this candidate layer. A later
                # pricing call without the original enumeration must retain it.
                saved = dict(prepared, candidate_generation=layers['candidate_generation'])
                self.assertTrue(summarize_coverage(prepared=saved)['coverage_summary']['truncated'])
                problem = priced_problem(out, saved, {'C': {'value': 1}}, {'baseline:q': {'work': 10}})
                result = optimize(problem)
                self.assertEqual(result['plan_universe']['completeness'], 'truncated')
                self.assertFalse(result['plan_universe']['global_rewrite_coverage_proven'])
        complete = augment_count_reuse(enumeration, builds)
        self.assertTrue(summarize_coverage(complete, prepared, cost_coverage={'complete': True})[
            'coverage_summary']['complete'])


if __name__ == '__main__':
    unittest.main()
