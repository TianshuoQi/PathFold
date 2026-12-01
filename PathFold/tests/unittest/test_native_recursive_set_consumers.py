"""Pure checks of the duplicate-insensitive boundary for recursive pair sets."""
import copy
import unittest

from myscripts.index_native_materialization import native_realizations
from myscripts.rewrite_index_query import render_query
from tests.unittest.test_native_endpoint_pairs import endpoint_fixture


def fixture():
    enumeration, query = endpoint_fixture(recursive=True)
    use = enumeration['uses'][0]
    nodes = [dict(kind=1, binding=name, children=[], cypher=name,
                  type='NODE', nullable=False) for name in ('s', 't')]
    use.update(outputs=copy.deepcopy(nodes), group_by=[], post_expressions=[], distinct=False)
    first = use['query_part']
    first.update(outputs=copy.deepcopy(nodes), group_by=[], aggregates=[], predicates=[], distinct=False)
    middle = dict(nodes=[], relationships=[], clauses=[], outputs=copy.deepcopy(nodes),
                  group_by=[], aggregates=[], predicates=[], distinct=False, input_bindings=['s', 't'])
    aggregate = dict(kind=5, name='COUNT', binding='', type='INT64', nullable=False,
                     cypher='COUNT(DISTINCT s)', children=[copy.deepcopy(nodes[0])])
    final = dict(middle, outputs=[aggregate], aggregates=[aggregate])
    enumeration['query_parts'].update({'q/0/1': middle, 'q/0/2': final})
    query = query.split(' RETURN ')[0] + ' WITH s,t WITH s,t RETURN COUNT(DISTINCT s) AS total'
    enumeration['input']['queries'][0]['cypher'] = query
    return enumeration, query


class NativeRecursiveSetConsumerTests(unittest.TestCase):
    def test_deterministic_projection_pipeline_reaches_a_proved_set_boundary(self):
        original, query = fixture()
        native, accesses, _, rejected = native_realizations(original, {'Source': 'id', 'Target': 'id'})
        self.assertFalse(rejected)
        use = native['uses'][0]
        self.assertNotIn('native_lowering_error', use)
        self.assertEqual(use['reads'][0]['native_recursive_set_consumer'], dict(
            kind='deterministic_downstream_set_projection', first_part=0, barrier_part=2))
        result = render_query(query, [use], accesses, {c['id']: c for c in native['candidates']})
        self.assertEqual(result['status'], 'rewritten', result)
        self.assertIn('COUNT(DISTINCT s)', result['cypher'])
        self.assertIn('RETURN DISTINCT', native['candidates'][0]['source_query'])

    def test_intermediate_distinct_is_a_sufficient_boundary(self):
        original, _ = fixture()
        original['query_parts']['q/0/1']['distinct'] = True
        original['input']['queries'][0]['cypher'] = original['input']['queries'][0]['cypher'].replace(
            'WITH s,t RETURN', 'WITH DISTINCT s,t RETURN')
        native, _, _, _ = native_realizations(original, {'Source': 'id', 'Target': 'id'})
        self.assertNotIn('native_lowering_error', native['uses'][0])
        self.assertEqual(native['uses'][0]['reads'][0]['native_recursive_set_consumer']['barrier_part'], 1)

    def test_multiplicity_sensitive_or_unproved_suffix_cannot_use_path_sets(self):
        for change in ('count', 'limit', 'skip', 'order', 'volatile', 'no-barrier', 'missing-part',
                       'missing-text', 'wrong-bound', 'path-output', 'union'):
            with self.subTest(change=change):
                original, query = fixture()
                if change == 'count':
                    original['query_parts']['q/0/2']['aggregates'][0]['cypher'] = 'COUNT(s)'
                    query = query.replace('COUNT(DISTINCT s)', 'COUNT(s)')
                elif change in ('limit', 'skip', 'order'):
                    clause = {'limit': 'LIMIT 1', 'skip': 'SKIP 1', 'order': 'ORDER BY s.id'}[change]
                    query = query.replace('WITH s,t WITH', 'WITH s,t ' + clause + ' WITH')
                elif change == 'volatile':
                    expression = dict(kind=4, name='RANDOM', binding='', type='DOUBLE',
                                      cypher='random()', children=[])
                    original['query_parts']['q/0/1']['outputs'].append(expression)
                    query = query.replace('WITH s,t RETURN', 'WITH s,t,random() AS x RETURN')
                elif change == 'no-barrier':
                    final = original['query_parts']['q/0/2']
                    final.update(aggregates=[], outputs=copy.deepcopy(original['query_parts']['q/0/1']['outputs']))
                    query = query.replace('COUNT(DISTINCT s) AS total', 's,t')
                elif change == 'missing-part':
                    del original['query_parts']['q/0/1']
                elif change == 'missing-text':
                    original['input']['queries'] = []
                elif change == 'wrong-bound':
                    original['uses'][0]['query_part']['relationships'][0]['lower_bound'] = 1
                elif change == 'path-output':
                    original['uses'][0]['post_expressions'].append(dict(
                        kind=1, binding='r', children=[], cypher='r', type='REL'))
                else:
                    query += ' UNION RETURN 0 AS total'
                if original['input']['queries']:
                    original['input']['queries'][0]['cypher'] = query
                native, accesses, _, _ = native_realizations(original, {'Source': 'id', 'Target': 'id'})
                self.assertEqual(len(native['uses']), 1)
                self.assertIn('native_lowering_error', native['uses'][0])
                result = render_query(query, native['uses'], accesses,
                                      {c['id']: c for c in native['candidates']})
                self.assertEqual(result['status'], 'unsupported', result)

    def test_parallel_paths_change_count_but_not_distinct_endpoint_count(self):
        # A real counterexample to treating a path set as an arbitrary bag:
        # two parallel 1-hop paths have two rows but only one endpoint pair.
        paths = [('s', 't'), ('s', 't')]
        pairs = set(paths)
        self.assertNotEqual(len(paths), len(pairs))
        self.assertEqual({s for s, _ in paths}, {s for s, _ in pairs})


if __name__ == '__main__':
    unittest.main()
