"""Execute destination-ID rewrites on isolated tiny graphs, never on SF1.

The baseline runs before materialization in a separate identical fixture, so
automatic FILL rewriting cannot accidentally supply the baseline result.
The fixture runner executes each requested query once, without warmup.
"""
import copy
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from myscripts.index_native_materialization import native_realizations
from myscripts.index_runtime_batches import runner_environment
from myscripts.rewrite_index_query import render_query


ROOT = Path(__file__).resolve().parents[2]
RUNNER = ROOT / 'build/tests/unittest/index_rewrite_fixture_runner'


def mapping_fixture(*, optional=False, prebound=False, predicate=None, primary_key='id', key_type='INT64',
                    allow_unsupported=False, endpoint_set=False, distinct=True):
    def prop(binding, name, datatype):
        return {'kind': 2, 'binding': binding, 'name': name, 'type': datatype,
                'nullable': name == 'title', 'children': [], 'cypher': f'`{binding}`.`{name}`'}

    candidate = {
        'id': 'destination', 'definition_key': 'proved-functional-destination', 'kind': 4,
        'keys': ['n1'], 'nodes': [{'binding': 'n0', 'labels': ['POST']},
                                {'binding': 'n1', 'labels': ['COMMENT', 'POST']}],
        'columns': [{'kind': 5, 'type': key_type, 'expression': prop('n0', primary_key, key_type)}],
        'source_query': 'MATCH (n1:COMMENT:POST)-[e0:REPLYOF*0..]->(n0:POST) '
                        f'RETURN DISTINCT n1 AS key_0,n0.{primary_key} AS value_0',
        'storage': {'kind': 'vertex', 'unique_key': True, 'resolves_destination_id': True,
                    'preserves_group_presence': True},
        'validation': {'semantic_proof': 'rule_checked_under_declared_contracts',
                       'source_binding': 'passed'},
    }
    # The fixture is a finite forest: every source has at most one root and
    # one path. Missing roots are permitted and exercise materialized presence.
    bound_predicate = [] if predicate is None else [{
        'kind': 4, 'binding': '', 'name': 'predicate', 'type': 'BOOL', 'nullable': True,
        'children': [prop('_t', 'title', 'STRING')],
        'cypher': predicate.replace('target.title', '`_t`.`title`'),
    }]
    if predicate == "target.title = 'wanted'":
        bound_predicate[0]['name'] = '='
        bound_predicate[0]['children'].append(dict(
            kind=0, binding='', name='', type='STRING', nullable=False,
            children=[], cypher="'wanted'"))
    clause = {'nodes': [0, 1], 'relationships': [0], 'optional': optional,
              'predicates': bound_predicate, 'bound_before': ['_s'] if optional or prebound else []}
    part = {
        'nodes': [{'binding': '_s', 'labels': ['COMMENT', 'POST']},
                  {'binding': '_t', 'labels': ['POST']}],
        'relationships': [{'binding': '_path', 'source': 0, 'destination': 1,
                           'types': ['REPLYOF'], 'directed': True, 'recursive': True,
                           'lower_bound': 0, 'upper_bound': 2**32 - 1}],
        'clauses': ([{'nodes': [0], 'relationships': [], 'optional': False,
                      'predicates': []}] if optional or prebound else []) + [clause],
        'input_bindings': [],
    }
    source_variable = {'kind': 1, 'binding': '_s', 'name': '', 'type': 'NODE',
                       'nullable': False, 'children': [], 'cypher': '`_s`'}
    source_label = {'kind': 4, 'binding': '', 'name': 'LABEL', 'type': 'STRING',
                    'nullable': False, 'children': [source_variable], 'cypher': 'LABEL(`_s`)'}
    use = {
        'source': 'functional-root/0/0', 'scope': 'local', 'candidate_ids': ['destination'],
        'definitions': [candidate['definition_key']],
        'reads': [{'bindings': {'_s': 'n1', '_t': 'n0', '_path': 'e0'},
                   'covered_relationships': [0], 'optional': optional,
                   'columns': {'destination-primary-key': 0},
                   'match_predicates': copy.deepcopy(bound_predicate)}],
        'aliases': {'_s': 'source', '_t': 'target'}, 'query_part': part,
        'remaining_relationships': [], 'remaining_filters': [] if optional else bound_predicate, 'recoveries': [],
        'outputs': [source_label, prop('_s', primary_key, key_type),
                    prop('_t', primary_key, key_type), prop('_t', 'title', 'STRING')],
        'distinct': False,
    }
    query = ('MATCH (source:COMMENT:POST) OPTIONAL ' if optional else
             'MATCH (source:COMMENT:POST) ' if prebound else '') + \
            'MATCH (source:COMMENT:POST)-[:REPLYOF*0..]->(target:POST) '
    if predicate is not None:
        query += 'WHERE ' + predicate + ' '
    query += f'RETURN label(source) AS sourceLabel,source.{primary_key} AS sourceKey,' \
             f'target.{primary_key} AS targetKey,target.title AS title ORDER BY sourceLabel,sourceKey'
    if endpoint_set:
        use['distinct'] = part['distinct'] = distinct
        if distinct:
            query = query.replace('RETURN ', 'RETURN DISTINCT ', 1)
        native, accesses, physical, rejected = native_realizations(
            {'candidates': [candidate], 'uses': [use]}, {'POST': primary_key, 'COMMENT': primary_key})
        if rejected:
            raise AssertionError(rejected)
        rewritten = render_query(query, native['uses'], accesses,
                                 {c['id']: c for c in native['candidates']}, stage_count=1)
        if rewritten['status'] != 'rewritten' and not allow_unsupported:
            raise AssertionError(rewritten)
        return query, rewritten.get('cypher'), physical['destination-native']['commands'], rewritten
    # Exercise a catalog migrated from the original scalar representation.
    # Its value and independent presence bit are populated from the query
    # that built that catalog. New catalogs materialize typed endpoint pairs.
    value, present = 'iv_root_id', 'iv_root_present'
    access = dict(native_kind='vertex', value_properties=[value], presence_property=present,
                  destination_identity=dict(binding='n0', label='POST', property=primary_key,
                                            value_column=0))
    builds = []
    for label in ('COMMENT', 'POST'):
        builds += [f'ALTER TABLE {label} ADD {value} {key_type}',
                   f'ALTER TABLE {label} ADD {present} BOOL DEFAULT false',
                   f'MATCH(s:{label})-[:REPLYOF*0..]->(t:POST) '
                   f'WITH DISTINCT s,t SET s.{value}=t.{primary_key}, s.{present}=true']
    rewritten = render_query(query, [use], {'destination': access},
                             {'destination': candidate}, stage_count=1)
    if rewritten['status'] != 'rewritten' and not allow_unsupported:
        raise AssertionError(rewritten)
    return query, rewritten.get('cypher'), builds, rewritten


def numeric_commands():
    return [
        'CREATE NODE TABLE POST(id INT64,title STRING,PRIMARY KEY(id))',
        'CREATE NODE TABLE COMMENT(id INT64,PRIMARY KEY(id))',
        'CREATE REL TABLE REPLYOF(FROM COMMENT TO COMMENT,FROM COMMENT TO POST)',
        "CREATE (:POST {id:0,title:'zero'}),(:POST {id:1,title:'wanted'}),"
        "(:POST {id:7,title:'blocked'}),(:POST {id:9})",
        'CREATE (:COMMENT {id:1}),(:COMMENT {id:2}),(:COMMENT {id:3}),'
        '(:COMMENT {id:7}),(:COMMENT {id:9})',
        'MATCH(c:COMMENT),(p:POST) WHERE c.id=1 AND p.id=1 CREATE(c)-[:REPLYOF]->(p)',
        'MATCH(c:COMMENT),(p:COMMENT) WHERE c.id=2 AND p.id=1 CREATE(c)-[:REPLYOF]->(p)',
        'MATCH(c:COMMENT),(p:POST) WHERE c.id=7 AND p.id=7 CREATE(c)-[:REPLYOF]->(p)',
        'MATCH(c:COMMENT),(p:POST) WHERE c.id=9 AND p.id=9 CREATE(c)-[:REPLYOF]->(p)',
    ]


@unittest.skipUnless(RUNNER.is_file(), 'Build index_rewrite_fixture_runner')
class DestinationIdentityExecutionTests(unittest.TestCase):
    def run_fixture(self, commands, queries):
        with tempfile.TemporaryDirectory(prefix='destination-identity-test-') as directory:
            folder = Path(directory)
            ip, op = folder / 'input.json', folder / 'output.json'
            ip.write_text(json.dumps({'commands': commands, 'queries': queries}))
            process = subprocess.run([str(RUNNER), str(ip), str(op)], capture_output=True,
                                     text=True, timeout=45, env=runner_environment())
            self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
            records = json.loads(op.read_text())['queries']
            self.assertEqual([record['id'] for record in records], [q['id'] for q in queries])
            self.assertTrue(all(record['ok'] for record in records), records)
            return {record['id']: record for record in records}

    def compare_pairs(self, commands, cases):
        # Each source/query executes once; no warmup, no second timing sample.
        original = self.run_fixture(commands, [
            {'id': name, 'cypher': fixture[0]} for name, fixture, expected in cases])
        builds = cases[0][1][2]
        self.assertTrue(all(fixture[2] == builds for name, fixture, expected in cases))
        rewritten = self.run_fixture(commands + builds, [
            {'id': name, 'cypher': fixture[1]} for name, fixture, expected in cases])
        for name, fixture, expected in cases:
            with self.subTest(case=name):
                self.assertEqual(original[name]['rows'], expected)
                self.assertEqual(rewritten[name]['columns'], original[name]['columns'])
                self.assertEqual(rewritten[name]['rows'], original[name]['rows'])

    def test_typed_numeric_collisions_zero_hops_chains_and_unstored_target_property(self):
        self.compare_pairs(numeric_commands(), [('mandatory', mapping_fixture(), [
            ['COMMENT', 1, 1, 'wanted'], ['COMMENT', 2, 1, 'wanted'],
            ['COMMENT', 7, 7, 'blocked'], ['COMMENT', 9, 9, ''],
            ['POST', 0, 0, 'zero'], ['POST', 1, 1, 'wanted'],
            ['POST', 7, 7, 'blocked'], ['POST', 9, 9, ''],
        ])])

    def test_prebound_carrier_is_not_rescanned_and_orphans_still_disappear(self):
        from myscripts.index_execution_boundaries import preserve_match_boundaries
        fixture = list(mapping_fixture(prebound=True))
        self.assertEqual(fixture[1].count('(`source`:`COMMENT`:`POST`)'), 1)
        self.assertIn('present', fixture[1])
        fixture[1] = preserve_match_boundaries(fixture[1])
        self.compare_pairs(numeric_commands(), [('prebound', fixture, [
            ['COMMENT', 1, 1, 'wanted'], ['COMMENT', 2, 1, 'wanted'],
            ['COMMENT', 7, 7, 'blocked'], ['COMMENT', 9, 9, ''],
            ['POST', 0, 0, 'zero'], ['POST', 1, 1, 'wanted'],
            ['POST', 7, 7, 'blocked'], ['POST', 9, 9, ''],
        ])])

    def test_partial_online_arithmetic_and_null_filter_preserve_matched_bag(self):
        # The division stays in WHERE, including the SQL-NULL branch. No
        # arithmetic is evaluated by the parameter-independent root source.
        predicate = "CASE WHEN target.title = 'blocked' THEN CAST(NULL,'INT64') ELSE 12 / (target.id + 1) END > 1"
        fixture = mapping_fixture(predicate=predicate)
        self.assertIn('12 /', fixture[1])
        self.compare_pairs(numeric_commands(), [('partial', fixture, [
            ['COMMENT', 1, 1, 'wanted'], ['COMMENT', 2, 1, 'wanted'],
            ['POST', 0, 0, 'zero'], ['POST', 1, 1, 'wanted'],
        ])])

    def test_optional_original_rows_and_fail_closed_for_unsupported_engine_correlation(self):
        ordinary = [
            ['COMMENT', 1, 1, 'wanted'], ['COMMENT', 2, 1, 'wanted'], ['COMMENT', 3, None, None],
            ['COMMENT', 7, 7, 'blocked'], ['COMMENT', 9, 9, ''],
            ['POST', 0, 0, 'zero'], ['POST', 1, 1, 'wanted'],
            ['POST', 7, 7, 'blocked'], ['POST', 9, 9, ''],
        ]
        wanted = [row if row[3] == 'wanted' else row[:2] + [None, None] for row in ordinary]
        # An omitted STRING property defaults to '' in this engine. Construct
        # SQL NULL explicitly so the regression really exercises unknown truth.
        predicate = "CASE WHEN target.title = 'blocked' THEN CAST(NULL, 'STRING') " \
                    "ELSE target.title END = 'wanted'"
        cases = [
            ('optional', mapping_fixture(optional=True, allow_unsupported=True), ordinary),
            ('residual-equality', mapping_fixture(optional=True, predicate="target.title = 'wanted'",
                                                  allow_unsupported=True), wanted),
            ('residual-null', mapping_fixture(optional=True, predicate=predicate,
                                              allow_unsupported=True), wanted),
        ]
        original = self.run_fixture(numeric_commands(), [
            {'id': name, 'cypher': fixture[0]} for name, fixture, expected in cases])
        for name, fixture, expected in cases:
            with self.subTest(case=name):
                self.assertEqual(original[name]['rows'], expected)
                self.assertEqual(fixture[3]['status'], 'unsupported')
                self.assertIn('Current engine', fixture[3]['reason'])
                self.assertIn('OPTIONAL correlation', fixture[3]['reason'])
                self.assertIsNone(fixture[1])

    def test_current_endpoint_set_keeps_distinct_and_optional_results_on_a_diamond(self):
        graph = numeric_commands() + [
            'MATCH(c:COMMENT {id:2}),(p:POST {id:1}) CREATE(c)-[:REPLYOF]->(p)']
        for optional, predicate in [(False, None), (True, None), (True, "target.title = 'wanted'")]:
            fixture = mapping_fixture(endpoint_set=True, optional=optional, predicate=predicate)
            baseline = self.run_fixture(graph, [{'id': 'q', 'cypher': fixture[0]}])['q']
            rewritten = self.run_fixture(graph + fixture[2], [{'id': 'q', 'cypher': fixture[1]}])['q']
            self.assertEqual(rewritten, baseline)
        bag = mapping_fixture(endpoint_set=True, distinct=False, allow_unsupported=True)
        self.assertEqual(bag[3]['status'], 'unsupported')
        rows = self.run_fixture(graph, [{'id': 'q', 'cypher': bag[0]}])['q']['rows']
        self.assertEqual(rows.count(['COMMENT', 2, 1, 'wanted']), 2)

    def test_non_id_string_primary_key_native_fill_and_lookup(self):
        commands = [
            'CREATE NODE TABLE POST(externalKey STRING,title STRING,PRIMARY KEY(externalKey))',
            'CREATE NODE TABLE COMMENT(externalKey STRING,PRIMARY KEY(externalKey))',
            'CREATE REL TABLE REPLYOF(FROM COMMENT TO COMMENT,FROM COMMENT TO POST)',
            "CREATE (:POST {externalKey:'same',title:'string root'}),"
            "(:POST {externalKey:'zero',title:'self root'})",
            "CREATE (:COMMENT {externalKey:'same'}),(:COMMENT {externalKey:'chain'}),"
            "(:COMMENT {externalKey:'orphan'})",
            "MATCH(c:COMMENT),(p:POST) WHERE c.externalKey='same' AND p.externalKey='same' "
            'CREATE(c)-[:REPLYOF]->(p)',
            "MATCH(c:COMMENT),(p:COMMENT) WHERE c.externalKey='chain' AND p.externalKey='same' "
            'CREATE(c)-[:REPLYOF]->(p)',
        ]
        fixture = mapping_fixture(primary_key='externalKey', key_type='STRING')
        self.compare_pairs(commands, [('string-key', fixture, [
            ['COMMENT', 'chain', 'same', 'string root'],
            ['COMMENT', 'same', 'same', 'string root'], ['POST', 'same', 'same', 'string root'],
            ['POST', 'zero', 'zero', 'self root'],
        ])])


if __name__ == '__main__':
    unittest.main()
