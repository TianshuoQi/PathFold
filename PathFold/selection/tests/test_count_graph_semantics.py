import copy
import unittest

from selection.count_graph_semantics import (
    CountSourceError, build_count_catalog, exact_graph_isomorphism,
    parse_fixed_count_source, validate_count_candidate,
)


def carrier(kind='derived_edge'):
    keys = ['n0', 'n1'] if kind == 'derived_edge' else ['n0']
    body = 'MATCH (`n0`:`Gene`)-[`e0`:`R`]-(`n1`:`Disease`)'
    target = 'Count_GD' if kind == 'derived_edge' else 'Gene'
    prop = 'count_gd'
    ddl = (f'CREATE REL TABLE IF NOT EXISTS `{target}`(FROM `Gene` TO `Disease`, `{prop}` INT64);'
           if kind == 'derived_edge' else
           f'ALTER TABLE `{target}` ADD IF NOT EXISTS `{prop}` INT64 DEFAULT 0;')
    source_return = ', '.join(f'`{key}` AS key_{i}' for i, key in enumerate(keys))
    fill_return = ', '.join(f'`{key}`.`id`' for key in keys)
    fill_target = '' if kind == 'derived_edge' else f'`{prop}`'
    fill = f'FILL `{target}`({fill_target}) FROM ({body} RETURN {fill_return}, COUNT(*));'
    candidate = dict(id='candidate', kind=1, predicates=[],
                     columns=[dict(kind=1, distinct=False, type='INT64')], keys=keys,
                     storage=dict(kind=kind, unique_key=True, covers_all_keys=True,
                                  preserves_group_presence=True, preserves_null=True,
                                  scalar_types=['INT64']),
                     nodes=[dict(binding='n0', labels=['Gene']), dict(binding='n1', labels=['Disease'])],
                     source_query=f'{body} RETURN {source_return}, COUNT(*) AS value_0',
                     validation=dict(source_binding='passed', semantic_proof='rule_checked_under_declared_contracts'))
    branch = dict(ddl=[ddl], endpoint_encoding='primary_keys', fill=fill,
                  labels=['Gene', 'Disease'] if kind == 'derived_edge' else ['Gene'],
                  presence_column=None, presence_count_column=prop if kind == 'vertex' else None,
                  target=target, value_columns=[prop])
    build = dict(branches=[branch], commands=[ddl, fill])
    return candidate, build


def change_fill(build, before, after):
    build['branches'][0]['fill'] = build['branches'][0]['fill'].replace(before, after)
    build['commands'][-1] = build['branches'][0]['fill']


class CountCatalogTest(unittest.TestCase):
    primary_keys = {'Gene': ('id',), 'Disease': ('id',)}

    def validate(self, candidate, build):
        return validate_count_candidate(candidate, build, primary_keys=self.primary_keys)

    def test_valid_relation_carrier_and_ordered_interface(self):
        candidate, build = carrier()
        result = self.validate(candidate, build)
        self.assertEqual(result['keys'], ['n0', 'n1'])
        self.assertEqual(result['edges'], [dict(uid='e0', src='n0', dst='n1', types=('R',), directed=False)])
        self.assertTrue(result['unique_key'])
        self.assertTrue(result['complete_source'])
        self.assertFalse(result['default_zero'])

    def test_vertex_zero_default_verified_in_actual_ddl(self):
        candidate, build = carrier('vertex')
        self.assertTrue(self.validate(candidate, build)['default_zero'])
        build['branches'][0]['ddl'][0] = build['branches'][0]['ddl'][0].replace(' DEFAULT 0', '')
        build['commands'][0] = build['branches'][0]['ddl'][0]
        with self.assertRaises(CountSourceError):
            self.validate(candidate, build)

    def test_rejects_swapped_or_non_identity_fill_keys(self):
        for before, after in [('`n0`.`id`, `n1`.`id`', '`n1`.`id`, `n0`.`id`'),
                              ('`n0`.`id`', '`n0`.`name`'),
                              ('`n0`.`id`', '`n1`.`id`')]:
            with self.subTest(after=after):
                candidate, build = carrier()
                change_fill(build, before, after)
                with self.assertRaises(CountSourceError):
                    self.validate(candidate, build)

    def test_rejects_non_primary_id_schema(self):
        candidate, build = carrier()
        with self.assertRaises(CountSourceError):
            validate_count_candidate(candidate, build, primary_keys={'Gene': ('name',), 'Disease': ('id',)})

    def test_label_specific_primary_keys_and_storage_capability_set(self):
        candidate, build = carrier()
        candidate['storage']['scalar_types'] = ['BOOL', 'DATE', 'DOUBLE', 'INT64', 'STRING', 'TIMESTAMP']
        change_fill(build, '`n0`.`id`', '`n0`.`GeneId`')
        change_fill(build, '`n1`.`id`', '`n1`.`DiseaseId`')
        keys = {'Gene': ('GeneId',), 'Disease': ('DiseaseId',)}
        checked = validate_count_candidate(candidate, build, primary_keys=keys)
        self.assertEqual(checked['key_properties'], {'n0': 'GeneId', 'n1': 'DiseaseId'})
        for before, after in [('`n0`.`GeneId`', '`n0`.`DiseaseId`'),
                              ('`n0`.`GeneId`', '`n1`.`DiseaseId`'),
                              ('`n1`.`DiseaseId`', '`n1`.`name`')]:
            with self.subTest(after=after):
                bad = copy.deepcopy(build)
                change_fill(bad, before, after)
                with self.assertRaises(CountSourceError):
                    validate_count_candidate(candidate, bad, primary_keys=keys)
        for capabilities in (['STRING', 'DOUBLE'], 'INT64', [None, 'INT64']):
            with self.subTest(capabilities=capabilities):
                bad = copy.deepcopy(candidate)
                bad['storage']['scalar_types'] = capabilities
                with self.assertRaises(CountSourceError):
                    validate_count_candidate(bad, build, primary_keys=keys)
        for bad_keys in ({'Gene': (), 'Disease': ('DiseaseId',)},
                         {'Gene': ('GeneId', 'version'), 'Disease': ('DiseaseId',)}):
            with self.subTest(keys=bad_keys):
                with self.assertRaises(CountSourceError):
                    validate_count_candidate(candidate, build, primary_keys=bad_keys)

    def test_comma_separated_fixed_patterns_are_fully_parsed(self):
        first = '(a:Gene)-[e:R]->(b:Disease)'
        second = '(a:Gene)-[f:R]->(b:Disease)'
        suffix = ' RETURN a AS key_0, b AS key_1, COUNT(*) AS value_0'
        comma = parse_fixed_count_source('MATCH ' + first + ', ' + second + suffix)
        clauses = parse_fixed_count_source('MATCH ' + first + ' MATCH ' + second + suffix)
        self.assertEqual(comma, clauses)
        self.assertEqual([edge['uid'] for edge in comma['edges']], ['e', 'f'])
        for extra in (', ', ', (z:Gene)', ', (a:Gene)-[e:R]->(b:Disease)',
                      ', (a:Gene)-[f:R]->(b:Disease)-[g:R]->(c:Gene)',
                      ', (a:Gene)-[f:R]->(b:Disease) WHERE a.id = 0'):
            with self.subTest(extra=extra):
                with self.assertRaises(CountSourceError):
                    parse_fixed_count_source('MATCH ' + first + extra + suffix)

    def test_rejects_count_distinct_or_nullable_expression(self):
        for replacement in ['COUNT(DISTINCT n0)', 'COUNT(n0.name)', 'SUM(0)', 'COUNT(*) + 0']:
            with self.subTest(replacement=replacement):
                candidate, build = carrier()
                change_fill(build, 'COUNT(*)', replacement)
                with self.assertRaises(CountSourceError):
                    self.validate(candidate, build)

    def test_rejects_predicates_optional_paths_and_extra_clauses(self):
        original = 'MATCH (a:Gene)-[e:R]-(b:Disease) RETURN a AS key_0, COUNT(*) AS value_0'
        for modified in [original.replace('MATCH', 'OPTIONAL MATCH'),
                         original.replace(' RETURN', ' WHERE a.id = b.id RETURN'),
                         original.replace('[e:R]', '[e:R*1..3]'),
                         original + ' LIMIT 0', original + ' UNION ' + original,
                         original.replace('COUNT(*)', 'COUNT(DISTINCT a)'),
                         original.replace('MATCH (a:Gene)-[e:R]-(b:Disease)',
                                          'MATCH (a:Gene)-[e:R]-(b:Disease), (a)-[f:R]-(b)')]:
            with self.subTest(modified=modified):
                with self.assertRaises(CountSourceError):
                    parse_fixed_count_source(modified)

    def test_rejects_source_fill_difference(self):
        candidate, build = carrier()
        change_fill(build, '`e0`:`R`', '`e0`:`S`')
        with self.assertRaises(CountSourceError):
            self.validate(candidate, build)

    def test_rejects_source_key_order_difference(self):
        candidate, build = carrier()
        candidate['source_query'] = candidate['source_query'].replace('`n0` AS key_0', '`n1` AS key_0')
        with self.assertRaises(CountSourceError):
            self.validate(candidate, build)

    def test_rejects_mismatched_commands_ddl_and_branch(self):
        for alteration in ['command', 'property', 'endpoint', 'column', 'type']:
            with self.subTest(alteration=alteration):
                candidate, build = carrier()
                branch = build['branches'][0]
                if alteration == 'command':
                    build['commands'].append('DROP TABLE Count_GD')
                else:
                    before, after = {'property': ('`count_gd`', '`wrong`'),
                                     'endpoint': ('FROM `Gene` TO `Disease`', 'FROM `Disease` TO `Gene`'),
                                     'column': (' INT64)', ' INT64, other INT64)'),
                                     'type': (' INT64', ' DOUBLE')}[alteration]
                    branch['ddl'][0] = branch['ddl'][0].replace(before, after)
                    build['commands'][0] = branch['ddl'][0]
                with self.assertRaises(CountSourceError):
                    self.validate(candidate, build)

    def test_catalog_excludes_invalid_and_rejects_duplicate_ids(self):
        good, build = carrier()
        bad = copy.deepcopy(good)
        bad['id'] = 'bad'
        bad['storage']['unique_key'] = False
        schema = dict(schema=dict(vertex_types=[dict(type_name=key, primary_keys=list(value))
                                                for key, value in self.primary_keys.items()]))
        enumeration = dict(input=dict(schema=schema), candidates=[good, bad])
        self.assertEqual(set(build_count_catalog(enumeration, {'candidate': build, 'bad': build})), {'candidate'})
        enumeration['candidates'].append(good)
        with self.assertRaises(CountSourceError):
            build_count_catalog(enumeration, {'candidate': build})

    def test_relationship_occurrences_must_have_distinct_bindings(self):
        query = ('MATCH (a:Gene)-[e:R]-(b:Disease) MATCH (a:Gene)-[e:R]-(b:Disease) '
                 'RETURN a AS key_0, COUNT(*) AS value_0')
        with self.assertRaises(CountSourceError):
            parse_fixed_count_source(query)

    def test_reversed_directed_spelling_has_same_semantic_endpoints(self):
        forward = parse_fixed_count_source('MATCH (a:Gene)-[e:R]->(b:Disease) RETURN a, COUNT(*)')
        reverse = parse_fixed_count_source('MATCH (b:Disease)<-[e:R]-(a:Gene) RETURN a, COUNT(*)')
        self.assertEqual(forward['edges'], reverse['edges'])


def graph(nodes, edges):
    return dict(nodes=nodes, edges=[dict(uid=f'e{i}', src=src, dst=dst, types=(label,), directed=directed)
                                  for i, (src, dst, label, directed) in enumerate(edges)])


class ExactGraphIsomorphismTest(unittest.TestCase):
    def test_undirected_order_and_names_do_not_matter(self):
        left = graph({'a': ('A',), 'b': ('B',)}, [('a', 'b', 'R', False)])
        right = graph({'y': ('B',), 'x': ('A',)}, [('y', 'x', 'R', False)])
        self.assertEqual(exact_graph_isomorphism(left, right), {'a': 'x', 'b': 'y'})

    def test_directed_reverse_is_not_equivalent(self):
        left = graph({'a': ('A',), 'b': ('B',)}, [('a', 'b', 'R', True)])
        right = graph({'a': ('A',), 'b': ('B',)}, [('b', 'a', 'R', True)])
        self.assertIsNone(exact_graph_isomorphism(left, right))

    def test_same_label_direction_is_constrained_by_fixed_interface(self):
        left = graph({'a': ('A',), 'b': ('A',)}, [('a', 'b', 'R', True)])
        right = graph({'x': ('A',), 'y': ('A',)}, [('y', 'x', 'R', True)])
        self.assertIsNotNone(exact_graph_isomorphism(left, right))
        self.assertIsNone(exact_graph_isomorphism(left, right, {'a': 'x'}))

    def test_directed_versus_undirected_is_not_equivalent(self):
        left = graph({'a': ('A',), 'b': ('B',)}, [('a', 'b', 'R', False)])
        right = copy.deepcopy(left)
        right['edges'][0]['directed'] = True
        self.assertIsNone(exact_graph_isomorphism(left, right))

    def test_parallel_edge_multiplicity_is_preserved(self):
        nodes = {'a': ('A',), 'b': ('B',), 'c': ('B',)}
        left = graph(nodes, [('a', 'b', 'R', False), ('a', 'b', 'R', False), ('a', 'c', 'R', False)])
        right = graph(nodes, [('a', 'b', 'R', False), ('a', 'b', 'R', False)])
        self.assertIsNone(exact_graph_isomorphism(left, right))
        right = graph(nodes, [('a', 'c', 'R', False), ('a', 'c', 'R', False), ('a', 'b', 'R', False)])
        self.assertIsNotNone(exact_graph_isomorphism(left, right))
        self.assertIsNone(exact_graph_isomorphism(left, right, {'b': 'b'}))

    def test_edge_labels_are_not_interchangeable(self):
        left = graph({'a': ('A',), 'b': ('B',)}, [('a', 'b', 'R', False)])
        right = graph({'a': ('A',), 'b': ('B',)}, [('a', 'b', 'S', False)])
        self.assertIsNone(exact_graph_isomorphism(left, right))

    def test_self_loop_is_not_two_node_self_join(self):
        left = graph({'a': ('A',), 'b': ('A',)}, [('a', 'a', 'R', False)])
        right = graph({'a': ('A',), 'b': ('A',)}, [('a', 'b', 'R', False)])
        self.assertIsNone(exact_graph_isomorphism(left, right))

    def test_isolated_nodes_cannot_be_discarded_or_relabeled(self):
        left = graph({'a': ('A',), 'b': ('B',), 'isolated': ('C',)}, [('a', 'b', 'R', False)])
        right = graph({'a': ('A',), 'b': ('B',)}, [('a', 'b', 'R', False)])
        self.assertIsNone(exact_graph_isomorphism(left, right))
        right['nodes']['isolated'] = ('D',)
        self.assertIsNone(exact_graph_isomorphism(left, right))

    def test_fixed_interface_must_be_injective_and_label_preserving(self):
        one = graph({'a': ('A',), 'b': ('B',)}, [('a', 'b', 'R', False)])
        self.assertIsNone(exact_graph_isomorphism(one, one, {'a': 'b'}))
        self.assertIsNone(exact_graph_isomorphism(one, one, {'a': 'a', 'b': 'a'}))
        self.assertIsNone(exact_graph_isomorphism(one, one, {'missing': 'a'}))

    def test_duplicate_relationship_ids_fail_closed(self):
        one = graph({'a': ('A',), 'b': ('B',)}, [('a', 'b', 'R', False), ('a', 'b', 'R', False)])
        one['edges'][1]['uid'] = one['edges'][0]['uid']
        self.assertIsNone(exact_graph_isomorphism(one, one))


if __name__ == '__main__':
    unittest.main()
