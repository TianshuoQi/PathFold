"""A stored row count eliminates repetitions of retained scalar expressions.

These tests compare real execution of the original bag query, an independently
executable first rewrite, and the implicit composition. They intentionally use
ordinary signed properties, NULL, overflow, parallel edges and absent groups.
"""
import copy
import unittest

from tests.unittest.test_sequential_count_index_rewrite import (
    Harness, PATTERN, PROBE, RUNNER, commands, fixture,
)


NAMED_PATTERN = 'MATCH (left:Left)-[r:R]->(anchor:Anchor)-[s:S]->(right:Right) '


def string_fixture():
    schema, candidates = fixture()
    for label in ('Anchor', 'Right'):
        vertex = next(v for v in schema['schema']['vertex_types'] if v['type_name'] == label)
        vertex['properties'].append({'property_id': len(vertex['properties']),
            'property_name': 'title', 'property_type': {'string': {'long_text': None}}})
    return schema, candidates


def string_commands(case):
    setup = commands(case)
    setup = [command.replace('PRIMARY KEY(id)', 'title STRING,PRIMARY KEY(id)')
             if command.startswith('CREATE NODE TABLE Anchor(') else command for command in setup]
    if case != 'empty':
        # The missing-region anchors carry extrema that must never create a
        # value or group. Query CASE creates NULL on anchor 4: persistent
        # property storage itself currently rejects assigning SQL NULL.
        for key, value in [(1, "'zeta'"), (2, "''"), (3, "'zzzz'"),
                           (4, "'ignored'"), (5, "'alpha'")]:
            setup.append(f'MATCH (anchor:Anchor) WHERE anchor.id={key} SET anchor.title={value}')
    return setup


def string_aggregate_query(value, *, intermediate=False, grouped=False):
    if intermediate:
        prefix = 'MATCH (anchor:Anchor)-[:S]->(right:Right) WHERE anchor.a_count<>0 '
        count = 'SUM(anchor.a_count)'
        total = 'anchor.value*anchor.a_count'
        nonnull = 'SUM(CASE WHEN (' + value + ') IS NULL THEN 0 ELSE anchor.a_count END)'
    else:
        prefix, count, total, nonnull = NAMED_PATTERN, 'COUNT(left)', 'anchor.value', 'COUNT(' + value + ')'
    return prefix + 'RETURN ' + ('anchor.id AS id,' if grouped else '') + (
        count + ' AS n,SUM(' + total + ') AS total,MIN(' + value + ') AS minimum,'
        'MAX(' + value + ') AS maximum,' + nonnull + ' AS nonnull,'
        'COUNT(DISTINCT ' + value + ') AS distinct_values,'
        'MIN(DISTINCT ' + value + ') AS distinct_minimum,'
        'MAX(DISTINCT ' + value + ') AS distinct_maximum') + (' ORDER BY id' if grouped else '')


def aggregate_query(value, *, intermediate=False, grouped=False):
    if intermediate:
        prefix = ('MATCH (anchor:Anchor)-[:S]->(right:Right) '
                  'WHERE anchor.a_count<>0 ')
        count = ('SUM(anchor.a_count)' if grouped else
                 'CASE WHEN SUM(anchor.a_count) IS NULL THEN 0 '
                 'ELSE SUM(anchor.a_count) END')
        summed = '(' + value + ')*anchor.a_count'
        nonnull = 'SUM(CASE WHEN (' + value + ') IS NULL THEN 0 ELSE anchor.a_count END)'
    else:
        prefix, count, summed = NAMED_PATTERN, 'COUNT(left)', value
        nonnull = 'COUNT(' + value + ')'
    return prefix + 'RETURN ' + ('anchor.id AS id,' if grouped else '') + count + (
        ' AS n,SUM(' + summed + ') AS total,MIN(' + value + ') AS minimum,'
        'MAX(' + value + ') AS maximum,' + nonnull + ' AS nonnull,'
        'COUNT(DISTINCT ' + value + ') AS distinct_values') + (' ORDER BY id' if grouped else '')


@unittest.skipUnless(PROBE.is_file(), 'Build check_index_rewrites')
class RetainedAggregateMetadataTests(Harness, unittest.TestCase):
    def assert_both_counts(self, row):
        properties, relations = self.reads(row)
        self.assertTrue(row['automatic_rewrite_success'], row)
        self.assertTrue({'a_count', 'b_count'}.issubset(properties), row)
        self.assertFalse({'R', 'S'} & relations, row)

    def test_signed_retained_operands_and_mixed_aggregates_compose(self):
        _, candidates = fixture()
        values = ('anchor.value', 'anchor.value*anchor.value+anchor.value-1',
            "CASE WHEN anchor.id=4 THEN CAST(NULL,'INT64') ELSE anchor.value END")
        queries = {}
        for i, value in enumerate(values):
            for grouped in (False, True):
                for mid in (False, True):
                    queries[f'{i}-{grouped}-{mid}'] = aggregate_query(
                        value, grouped=grouped, intermediate=mid)
        for row in self.probe(candidates, queries).values():
            self.assert_both_counts(row)

    def test_count_of_every_required_identity_can_continue_after_first_index(self):
        _, candidates = fixture()
        queries = {}
        for identity in ('left', 'anchor', 'right', 'r', 's'):
            queries[identity] = NAMED_PATTERN + f'RETURN COUNT({identity}) AS n'
            queries[identity + '-grouped'] = NAMED_PATTERN + (
                f'RETURN anchor.id AS id,COUNT({identity}) AS n ORDER BY id')
        for reverse in (False, True):
            names = ('b_count', 'a_count') if reverse else ('a_count', 'b_count')
            _, ordered = fixture(names)
            for row in self.probe(ordered, queries, names).values():
                self.assert_both_counts(row)

    def test_min_max_use_presence_without_multiplying_values(self):
        _, candidates = fixture()
        queries = {function: PATTERN + f'RETURN {function}(anchor.value) AS value'
                   for function in ('MIN', 'MAX')}
        for row in self.probe(candidates, queries).values():
            self.assert_both_counts(row)

    def test_nullable_count_and_distinct_counts_are_independently_executable(self):
        _, candidates = fixture()
        value = "CASE WHEN anchor.id=4 THEN CAST(NULL,'INT64') ELSE anchor.value END"
        queries = {function + ('-distinct' if distinct else '-all'): PATTERN + 'RETURN ' + function + '(' +
                   ('DISTINCT ' if distinct else '') + value + ') AS value'
                   for function, distinct in [('COUNT', False), ('COUNT', True), ('MIN', True), ('MAX', True)]}
        for row in self.probe(candidates, queries).values():
            self.assert_both_counts(row)

    def test_retained_string_counts_and_extrema_compose_with_integer_aggregates(self):
        schema, candidates = string_fixture()
        queries = {}
        for label, value in [('property', 'anchor.title'),
                             ('nullable', "CASE WHEN anchor.id=4 THEN CAST(NULL,'STRING') ELSE anchor.title END"),
                             ('literal', "'fixed'"),
                             ('null', "CAST(NULL,'STRING')")]:
            for grouped in (False, True):
                for mid in (False, True):
                    queries[f'{label}-{grouped}-{mid}'] = string_aggregate_query(
                        value, grouped=grouped, intermediate=mid)
        for row in self.probe(candidates, queries, declared_schema=schema).values():
            self.assert_both_counts(row)
        hidden = 'MATCH (anchor:Anchor)-[:S]->(right:Right) RETURN MIN(right.title) AS value'
        row = self.probe([candidates[1]], {'hidden': hidden}, declared_schema=schema)['hidden']
        self.assertFalse(row['automatic_rewrite_success'], row)
        self.assertIn('S', self.reads(row)[1])

    def test_hidden_or_non_total_operands_and_unsupported_aggregates_keep_original_graph(self):
        _, candidates = fixture()
        prefix = 'MATCH (anchor:Anchor)-[:S]->(right:Right) '
        queries = {
            'hidden-sum': prefix + 'RETURN SUM(right.value) AS value',
            'hidden-min': prefix + 'RETURN MIN(right.value) AS value',
            'hidden-max': prefix + 'RETURN MAX(right.value) AS value',
            'mixed-hidden': prefix + 'RETURN SUM(anchor.value),MIN(right.value)',
            'cross-predicate': prefix + 'WHERE anchor.value=right.value RETURN MAX(anchor.value)',
            'division': prefix + 'RETURN SUM(anchor.value/(anchor.id-1)) AS value',
            'arbitrary-function': prefix + 'RETURN SUM(abs(anchor.value)) AS value',
            'hidden-avg': prefix + 'RETURN AVG(right.value) AS value',
            'mixed-hidden-avg': prefix + 'RETURN SUM(anchor.value),AVG(right.value)',
            'distinct-sum': prefix + 'RETURN SUM(DISTINCT anchor.value) AS value',
            'optional-min': 'MATCH (anchor:Anchor) OPTIONAL MATCH '
                            '(anchor)-[:S]->(right:Right) RETURN MIN(anchor.value) AS value',
        }
        for label, row in self.probe([candidates[1]], queries).items():
            self.assertFalse(row['automatic_rewrite_success'], (label, row))
            self.assertIn('S', self.reads(row)[1], (label, row))

    def test_floating_sum_is_not_accepted_as_integer_wrapping_arithmetic(self):
        schema, candidates = fixture()
        schema = copy.deepcopy(schema)
        schema['schema']['vertex_types'][1]['properties'][1]['property_type'] = {
            'primitive_type': 'DT_DOUBLE'}
        query = PATTERN + 'RETURN SUM(anchor.value) AS total'
        row = self.probe(candidates, {'floating': query}, declared_schema=schema)['floating']
        self.assertFalse(row['automatic_rewrite_success'], row)
        self.assertEqual({'R', 'S'}, self.reads(row)[1])


@unittest.skipUnless(RUNNER.is_file(), 'Build index_rewrite_fixture_runner')
class RetainedAggregateExecutionTests(Harness, unittest.TestCase):
    def test_retained_integer_average_and_sum_use_the_same_row_weights(self):
        _, candidates = fixture()
        queries = {'average': 'MATCH (anchor:Anchor)-[:S]->(right:Right) '
                              'RETURN SUM(anchor.value),AVG(anchor.value)'}
        for case in ('bags', 'no-right', 'empty'):
            with self.subTest(case=case):
                data = commands(case)
                expected = self.execute(data, queries, implicit=False)['average']
                actual = self.execute(data + candidates[1]['fills'], queries,
                                      implicit=True)['average']
                self.same_result(expected, actual)

    def test_typed_null_constant_tests_keep_count_lowering_condition(self):
        query = "RETURN CAST(NULL,'STRING') IS NULL AS string_null," \
            "CAST(NULL,'STRING') IS NOT NULL AS string_present," \
            "CAST(NULL,'INT64') IS NULL AS integer_null," \
            "CAST(NULL,'INT64') IS NOT NULL AS integer_present," \
            "'fixed' IS NULL AS value_null,'fixed' IS NOT NULL AS value_present"
        row = self.execute([], {'constants': query}, implicit=False)['constants']
        self.assertEqual(row['rows'], [[True, False, True, False, False, True]])

    def test_string_duplicates_nulls_and_empty_groups_keep_executable_intermediates(self):
        _, candidates = string_fixture()
        fills = [candidate['fills'][0] for candidate in candidates]
        originals, mids = {}, {}
        for label, value in [('property', 'anchor.title'),
                             ('nullable', "CASE WHEN anchor.id=4 THEN CAST(NULL,'STRING') ELSE anchor.title END"),
                             ('literal', "'fixed'"),
                             ('null', "CAST(NULL,'STRING')")]:
            for grouped in (False, True):
                name = label + ('-grouped' if grouped else '-global')
                originals[name] = string_aggregate_query(value, grouped=grouped)
                mids[name + '-intermediate'] = string_aggregate_query(
                    value, grouped=grouped, intermediate=True)
        for case in ('bags', 'no-left', 'no-right', 'empty'):
            with self.subTest(case=case):
                setup = string_commands(case)
                baseline = self.execute(setup, originals, implicit=False)
                first = self.execute(setup + candidates[0]['fills'], mids, implicit=False)
                actual = self.execute(setup + fills, dict(originals, **mids), implicit=True)
                for name in originals:
                    self.same_result(baseline[name], first[name + '-intermediate'])
                    self.same_result(baseline[name], actual[name])
                    self.same_result(baseline[name], actual[name + '-intermediate'])
                if case == 'bags':
                    self.assertEqual(baseline['property-global']['rows'],
                                     [[13, 65, 'alpha', 'zeta', 13, 3, 'alpha', 'zeta']])
                    self.assertEqual(baseline['nullable-global']['rows'],
                                     [[13, 65, 'alpha', 'zeta', 11, 2, 'alpha', 'zeta']])
                    self.assertEqual(baseline['null-global']['rows'],
                                     [[13, 65, None, None, 0, 0, None, None]])

    def test_original_and_executable_intermediate_preserve_signed_null_zero_and_empty_groups(self):
        _, candidates = fixture()
        fills = [candidate['fills'][0] for candidate in candidates]
        values = {
            'signed': 'anchor.value',
            'zero': 'CASE WHEN anchor.id=1 THEN 0 ELSE anchor.value END',
            'nullable': "CASE WHEN anchor.id=4 THEN CAST(NULL,'INT64') ELSE anchor.value END",
            'all-null': "CASE WHEN anchor.id<>0 THEN CAST(NULL,'INT64') ELSE anchor.value END",
            'wrap-multiply': 'anchor.value*4611686018427387904',
            'wrap-add': 'anchor.value+9223372036854775807',
        }
        originals, mids = {}, {}
        for label, value in values.items():
            for grouped in (False, True):
                name = label + ('-grouped' if grouped else '-global')
                originals[name] = aggregate_query(value, grouped=grouped)
                mids[name + '-intermediate'] = aggregate_query(value, grouped=grouped, intermediate=True)
        for case in ('bags', 'no-left', 'no-right', 'empty'):
            with self.subTest(case=case):
                setup = commands(case)
                if case != 'empty':
                    # Values on carriers missing one region must affect no
                    # real group, including MIN/MAX extrema and nullable SUM.
                    setup += ['MATCH (anchor:Anchor) WHERE anchor.id=2 SET anchor.value=-999',
                              'MATCH (anchor:Anchor) WHERE anchor.id=3 SET anchor.value=999']
                baseline = self.execute(setup, originals, implicit=False)
                executable = self.execute(setup + fills, mids, implicit=False)
                implicit = self.execute(setup + fills, dict(originals, **mids), implicit=True)
                for name in originals:
                    self.same_result(baseline[name], executable[name + '-intermediate'])
                    self.same_result(baseline[name], implicit[name])
                    self.same_result(baseline[name], implicit[name + '-intermediate'])

    def test_required_node_and_relationship_counts_preserve_parallel_edge_multiplicity(self):
        _, candidates = fixture()
        fills = [candidate['fills'][0] for candidate in candidates]
        queries = {}
        for identity in ('left', 'anchor', 'right', 'r', 's'):
            queries[identity] = NAMED_PATTERN + f'RETURN COUNT({identity}) AS n'
            queries[identity + '-grouped'] = NAMED_PATTERN + (
                f'RETURN anchor.id AS id,COUNT({identity}) AS n ORDER BY id')
        for case in ('bags', 'no-left', 'no-right', 'empty'):
            with self.subTest(case=case):
                baseline = self.execute(commands(case), queries, implicit=False)
                actual = self.execute(commands(case) + fills, queries, implicit=True)
                for name in queries:
                    self.same_result(baseline[name], actual[name])


if __name__ == '__main__':
    unittest.main()
