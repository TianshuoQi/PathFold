"""Presence compaction must preserve absent groups and genuine zero results."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from myscripts.index_native_presence import count_presence, presence_condition
from myscripts.index_native_materialization import native_realizations
from myscripts.estimate_bi_index_costs import Statistics, estimate_storage
from myscripts.index_runtime_batches import runner_environment
from myscripts.rewrite_index_query import read_access


ROOT = Path(__file__).resolve().parents[2]
RUNNER = ROOT / 'build/tests/unittest/index_rewrite_fixture_runner'


def candidate(expression='COUNT(DISTINCT r)'):
    return {'id': 'I-count', 'kind': 1, 'definition_key': 'count', 'keys': ['p'],
            'nodes': [{'binding': 'p', 'labels': ['P']}, {'binding': 'm', 'labels': ['M']}],
            'columns': [{'kind': 8, 'type': 'INT64'}], 'storage': {'kind': 'vertex'},
            'source_query': 'MATCH (p:P)-[r:R]->(m:M) RETURN p AS key_0, ' + expression + ' AS value_0'}


class PresenceProofTests(unittest.TestCase):
    def test_nonzero_comparison_requires_count_presence_and_zero_default(self):
        proof = count_presence(candidate('COUNT(*)'))
        access = {'presence_count_property': 'count_value', 'presence_proof': proof}
        self.assertEqual(presence_condition(access, 'p'), 'p.`count_value` <> 0')
        self.assertEqual(presence_condition({'presence_property': 'present'}, 'p'), 'p.`present` = true')
        for invalid in ({}, dict(proof, default=-1), dict(proof, rule='arbitrary_sum')):
            with self.assertRaisesRegex(ValueError, 'presence protocol'):
                presence_condition(dict(access, presence_proof=invalid), 'p')

    def test_positive_counts_use_no_extra_byte_or_column(self):
        statistics = Statistics({'vertex_type_statistics': [
            {'type_name': 'P', 'count': 3}, {'type_name': 'M', 'count': 2}],
            'edge_type_statistics': []})
        for expression in ('COUNT(*)', 'COUNT(r)', 'COUNT(DISTINCT r)', 'COUNT(m)', 'COUNT(DISTINCT m)'):
            with self.subTest(expression=expression):
                c = candidate(expression)
                self.assertIsNotNone(count_presence(c))
                _, accesses, builds, rejected = native_realizations({'candidates': [c]}, {'P': 'id', 'M': 'id'})
                self.assertFalse(rejected)
                self.assertIsNone(accesses['I-count-native']['presence_property'])
                ddl = '\n'.join(builds['I-count-native']['commands'])
                self.assertIn('INT64 DEFAULT 0', ddl)
                self.assertNotIn('_present', ddl)
                size = estimate_storage(c, {'rows': 2}, statistics)
                self.assertEqual(size['estimated_bytes'], 27)
                self.assertEqual(size['row_width_assumptions']['dense_presence_bytes'], 0)

    def test_zero_nullable_and_optional_counts_do_not_supply_presence(self):
        for expression in ('SUM(m.score)', 'COUNT(m.score)', 'COUNT(DISTINCT m.score)',
                           'COUNT(CASE WHEN m.score>0 THEN m ELSE NULL END)', 'COUNT(missing)', 'COUNT(*) - 1'):
            with self.subTest(expression=expression):
                self.assertIsNone(count_presence(candidate(expression)))
        c = candidate('COUNT(m)')
        c['source_query'] = c['source_query'].replace('MATCH (p:P)-[r:R]->(m:M)',
            'MATCH (p:P) OPTIONAL MATCH (p)-[r:R]->(m:M)')
        self.assertIsNone(count_presence(c))
        c = candidate('COUNT(m)')
        c['source_query'] = 'MATCH(p:P) WHERE exists(m) RETURN p AS key_0, COUNT(m) AS value_0'
        self.assertIsNone(count_presence(c))

    def test_any_proved_column_can_identify_multi_value_group(self):
        c = candidate('SUM(m.score), COUNT(*)')
        c['columns'] *= 2
        proof = count_presence(c)
        self.assertEqual(proof['column'], 1)
        _, a, b, rejected = native_realizations({'candidates': [c]}, {'P': 'id', 'M': 'id'})
        self.assertFalse(rejected)
        self.assertTrue(a['I-count-native']['presence_count_property'].endswith('_v1'))
        self.assertIn('`iv_count-native_v1` INT64 DEFAULT 0;', '\n'.join(b['I-count-native']['commands']))

    @unittest.skipUnless(RUNNER.is_file(), 'Build index_rewrite_fixture_runner')
    def test_real_grouped_and_optional_reads_keep_absent_and_zero_groups(self):
        commands = ['CREATE NODE TABLE P(id INT64,PRIMARY KEY(id))',
                    'CREATE NODE TABLE M(id INT64,score INT64,PRIMARY KEY(id))',
                    'CREATE REL TABLE R(FROM P TO M)',
                    'CREATE (:P{id:1}),(:P{id:2}),(:P{id:3})',
                    'CREATE (:M{id:1,score:1}),(:M{id:2,score:-1}),(:M{id:3,score:5})',
                    'MATCH(p:P),(m:M) WHERE p.id=1 AND m.id<3 CREATE(p)-[:R]->(m)',
                    'MATCH(p:P),(m:M) WHERE p.id=3 AND m.id=3 CREATE(p)-[:R]->(m)']
        queries = []
        for name, expression in [('count', 'COUNT(DISTINCT r)'), ('sum', 'SUM(m.score)')]:
            c = candidate(expression); c['id'] = 'I-' + name
            native, accesses, builds, rejected = native_realizations({'candidates': [c]}, {'P': 'id', 'M': 'id'})
            self.assertFalse(rejected)
            commands.extend(builds[c['id'] + '-native']['commands'])
            for optional in (False, True):
                predicates = []
                patterns, values, missing = read_access(native['candidates'][0],
                    {'bindings': {'p': 'p'}, 'optional': optional}, accesses[c['id'] + '-native'],
                    'view', {}, presence_predicates=predicates)
                baseline = (('MATCH(p:P) OPTIONAL ' if optional else '') +
                    'MATCH(p:P)-[r:R]->(m:M) RETURN p.id AS id, ' + expression + ' AS value ORDER BY id')
                if optional:
                    # The existing bound key stays alive when its group is absent.
                    fallback = '0' if name == 'count' else "CAST(NULL,'INT64')"
                    read = 'MATCH(p:P) RETURN p.id AS id, CASE WHEN ' + missing + ' THEN ' + fallback + ' ELSE ' + values[0] + ' END AS value ORDER BY id'
                else:
                    read = 'MATCH ' + ','.join(patterns) + (' WHERE ' + ' AND '.join(predicates) if predicates else '') + ' RETURN p.id AS id, ' + values[0] + ' AS value ORDER BY id'
                # SUM over a failed OPTIONAL includes a NULL input; compare its
                # engine result explicitly instead of inventing a zero default.
                queries += [{'id': name + str(optional) + '-baseline', 'cypher': baseline},
                            {'id': name + str(optional) + '-read', 'cypher': read}]
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory); ip, op = folder/'in.json', folder/'out.json'
            ip.write_text(json.dumps({'commands': commands, 'queries': queries}))
            process = subprocess.run([str(RUNNER), str(ip), str(op)], capture_output=True,
                                     text=True, timeout=45, env=runner_environment())
            self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
            result = json.loads(op.read_text())['queries']
            self.assertTrue(all(x['ok'] for x in result), result)
            for baseline, rewritten in zip(result[::2], result[1::2]):
                self.assertEqual(baseline['rows'], rewritten['rows'], baseline['id'])
            self.assertEqual(result[0]['rows'], [[1, 2], [3, 1]])
            self.assertEqual(result[2]['rows'], [[1, 2], [2, 0], [3, 1]])
            self.assertEqual(result[4]['rows'], [[1, 0], [3, 5]])


if __name__ == '__main__':
    unittest.main()
