"""Inline MATCH properties constrain each occurrence of a shared variable."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from myscripts.index_runtime_batches import runner_environment


ROOT = Path(__file__).resolve().parents[2]
RUNNER = Path(os.environ.get('NEUG_REWRITE_FIXTURE',
                            ROOT / 'build/tests/unittest/index_rewrite_fixture_runner'))


def graph():
    return [
        'CREATE NODE TABLE P(id INT64,v INT64,PRIMARY KEY(id))',
        'CREATE REL TABLE R(FROM P TO P,weight INT64)',
        'CREATE(:P{id:1,v:1}),(:P{id:2,v:2}),(:P{id:3,v:1}),(:P{id:4,v:0})',
        'MATCH(a:P),(b:P) WHERE a.id=1 AND b.id=2 CREATE(a)-[:R{weight:7}]->(b)',
        'MATCH(a:P),(b:P) WHERE a.id=1 AND b.id=2 CREATE(a)-[:R{weight:7}]->(b)',
        'MATCH(a:P),(b:P) WHERE a.id=1 AND b.id=4 CREATE(a)-[:R{weight:9}]->(b)',
        'MATCH(a:P) WHERE a.id=1 CREATE(a)-[:R{weight:11}]->(a)',
    ]


@unittest.skipUnless(RUNNER.is_file(), 'build index_rewrite_fixture_runner first')
class MatchPropertyMapScopeTests(unittest.TestCase):
    def execute(self, queries, commands=None):
        with tempfile.TemporaryDirectory(prefix='neug-match-property-scope-') as directory:
            folder = Path(directory)
            source, target = folder / 'input.json', folder / 'output.json'
            source.write_text(json.dumps(dict(commands=graph() if commands is None else commands,
                queries=[dict(id=key, cypher=value) for key, value in queries.items()])))
            process = subprocess.run([str(RUNNER), str(source), str(target)],
                env=runner_environment(implicit_rewrite=False), capture_output=True,
                text=True, timeout=60)
            if os.environ.get('NEUG_MATCH_SCOPE_ARTIFACT_DIR'):
                archive = Path(os.environ['NEUG_MATCH_SCOPE_ARTIFACT_DIR']) / self._testMethodName
                archive.mkdir(parents=True, exist_ok=False)
                (archive / 'input.json').write_bytes(source.read_bytes())
                if target.exists():
                    (archive / 'output.json').write_bytes(target.read_bytes())
                (archive / 'stdout.log').write_text(process.stdout)
                (archive / 'stderr.log').write_text(process.stderr)
                (archive / 'process.json').write_text(json.dumps(dict(
                    runner=str(RUNNER), exit_code=process.returncode), indent=2))
            self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
            report = json.loads(target.read_text())['queries']
            self.assertTrue(all(row['ok'] for row in report), report)
            return {row['id']: {key: row[key] for key in ('rows', 'columns', 'types')}
                    for row in report}

    def test_each_occurrence_retains_a_conflicting_property_condition(self):
        result = self.execute({
            'same-clause': 'MATCH(a:P{v:1}),(a{v:2}) RETURN a.id AS person',
            'later-clause': 'MATCH(a:P{v:1}) MATCH(a{v:2}) RETURN a.id AS person',
            'where': 'MATCH(a:P) WHERE a.v=1 AND a.v=2 RETURN a.id AS person',
        })
        self.assertEqual(result['where']['rows'], [])
        self.assertEqual(result['same-clause'], result['where'])
        self.assertEqual(result['later-clause'], result['where'])

    def test_optional_conflict_null_extends_and_matching_maps_keep_parallel_rows(self):
        tail = 'RETURN a.id AS person,b.id AS neighbor ORDER BY person,neighbor'
        result = self.execute({
            'inline': 'MATCH(a:P{v:1}) OPTIONAL MATCH(a{v:2})-[r:R{weight:7}]->(b:P) ' + tail,
            'where': 'MATCH(a:P) WHERE a.v=1 OPTIONAL MATCH(a)-[r:R]->(b:P) '
                     'WHERE a.v=2 AND r.weight=7 ' + tail,
            'matching': 'MATCH(a:P{v:1}) OPTIONAL MATCH(a{v:1})-[:R{weight:7}]->(b:P) ' + tail,
            'no-repeated-map': 'MATCH(a:P{v:1}) OPTIONAL MATCH(a)-[:R{weight:7}]->(b:P) ' + tail,
        })
        self.assertEqual(result['inline'], result['where'])
        self.assertEqual(result['inline']['rows'], [[1, None], [3, None]])
        self.assertEqual(result['matching'], result['no-repeated-map'])
        self.assertEqual(result['matching']['rows'], [[1, 2], [1, 2], [3, None]])

    def test_with_alias_and_duplicate_outer_rows_keep_current_optional_condition(self):
        tail = 'RETURN p.id AS person,token,b.id AS neighbor ORDER BY person,token,neighbor'
        prefix = 'MATCH(a:P{v:1}) UNWIND [7,7,8] AS token WITH a AS p,token '
        result = self.execute({
            'inline': prefix + 'OPTIONAL MATCH(p{v:2})-[:R]->(b:P) ' + tail,
            'where': prefix + 'OPTIONAL MATCH(p)-[:R]->(b:P) WHERE p.v=2 ' + tail,
        })
        self.assertEqual(result['inline'], result['where'])
        self.assertEqual(result['inline']['rows'],
                         [[person, token, None] for person in (1, 3) for token in (7, 7, 8)])

    def test_explicit_where_is_conjoined_with_every_inline_property(self):
        result = self.execute({
            'contradictory': 'MATCH(a:P{v:1}) WHERE a.v=2 RETURN a.id AS person',
            'narrow': 'MATCH(a:P{v:1}) WHERE a.id=3 RETURN a.id AS person',
            'later': 'MATCH(a:P{v:1}) MATCH(a{v:1}) WHERE a.id=3 RETURN a.id AS person',
        })
        self.assertEqual(result['contradictory']['rows'], [])
        self.assertEqual(result['narrow']['rows'], [[3]])
        self.assertEqual(result['later'], result['narrow'])

    def test_correlated_subquery_uses_its_own_map_and_where(self):
        tail = 'RETURN a.id AS person ORDER BY person'
        result = self.execute({
            'inline': 'MATCH(a:P{v:1}) WHERE EXISTS { MATCH(a{v:2})-[:R]->(b:P) } ' + tail,
            'where': 'MATCH(a:P) WHERE a.v=1 AND EXISTS { MATCH(a)-[:R]->(b:P) WHERE a.v=2 } ' + tail,
            'matching': 'MATCH(a:P{v:1}) WHERE EXISTS { MATCH(a{v:1})-[r:R{weight:7}]->(b:P) '
                        'WHERE b.v=2 } ' + tail,
            'negative': 'MATCH(a:P{v:1}) WHERE NOT EXISTS { MATCH(a{v:2})-[:R]->(b:P) } ' + tail,
        })
        self.assertEqual(result['inline'], result['where'])
        self.assertEqual(result['inline']['rows'], [])
        self.assertEqual(result['matching']['rows'], [[1]])
        self.assertEqual(result['negative']['rows'], [[1], [3]])

    def test_anonymous_nodes_relationship_maps_and_self_loop_identity(self):
        result = self.execute({
            'anonymous': 'MATCH(:P{v:1})-[:R{weight:7}]->(b:P{v:2}) '
                         'RETURN b.id AS neighbor ORDER BY neighbor',
            'loop-conflict': 'MATCH(a:P{v:1})-[:R{weight:11}]->(a{v:2}) RETURN a.id AS person',
            'loop-match': 'MATCH(a:P{v:1})-[:R{weight:11}]->(a{v:1}) RETURN a.id AS person',
        })
        self.assertEqual(result['anonymous']['rows'], [[2], [2]])
        self.assertEqual(result['loop-conflict']['rows'], [])
        self.assertEqual(result['loop-match']['rows'], [[1]])

    def test_null_value_is_not_a_match_and_write_properties_remain_values(self):
        result = self.execute({
            'inline-null': 'MATCH(a:P{v:CAST(NULL,"INT64")}) RETURN a.id AS person',
            'where-null': 'MATCH(a:P) WHERE a.v=CAST(NULL,"INT64") RETURN a.id AS person',
            'stored-values': 'MATCH(a:P) RETURN a.id AS person,a.v AS value ORDER BY person',
        })
        self.assertEqual(result['inline-null'], result['where-null'])
        self.assertEqual(result['inline-null']['rows'], [])
        self.assertEqual(result['stored-values']['rows'], [[1, 1], [2, 2], [3, 1], [4, 0]])

    def test_create_after_match_preserves_node_and_relationship_property_values(self):
        result = self.execute({
            'values': 'MATCH(a:P) RETURN a.id AS person,a.v AS value ORDER BY person',
            'new-edge': 'MATCH(a:P{id:1})-[r:R{weight:13}]->(b:P{v:5}) '
                        'RETURN a.id AS person,r.weight AS weight,b.id AS neighbor',
        }, commands=graph() + [
            'MATCH(a:P{id:1,v:1}) CREATE(a)-[:R{weight:13}]->(:P{id:5,v:5})',
        ])
        self.assertEqual(result['values']['rows'], [[1, 1], [2, 2], [3, 1], [4, 0], [5, 5]])
        self.assertEqual(result['new-edge']['rows'], [[1, 13, 5]])

    def test_collected_node_unwind_retains_identity_and_occurrence_predicates(self):
        prefix = ('MATCH(a:P) WHERE a.v=1 UNWIND [0,0] AS token '
                  'WITH collect(a) AS ns UNWIND ns AS n ')
        tail = 'RETURN n.id AS person,b.id AS neighbor ORDER BY person,neighbor'
        result = self.execute({
            'inline': prefix + 'MATCH(n{v:1}) OPTIONAL MATCH(n{v:2})-[:R{weight:7}]->(b:P) ' + tail,
            'where': prefix + 'MATCH(n) WHERE n.v=1 OPTIONAL MATCH(n)-[r:R]->(b:P) '
                     'WHERE n.v=2 AND r.weight=7 ' + tail,
            'matching': prefix + 'MATCH(n{v:1}) OPTIONAL MATCH(n{v:1})-[:R{weight:7}]->(b:P) ' + tail,
            'after-exists': prefix + 'MATCH(n{v:1}) WHERE EXISTS { MATCH(n)-[:R{weight:7}]->(:P) } '
                            'OPTIONAL MATCH(n{v:2})-[:R{weight:7}]->(b:P) ' + tail,
            'after-exists-where': prefix + 'MATCH(n) WHERE n.v=1 AND '
                            'EXISTS { MATCH(n)-[:R{weight:7}]->(:P) } '
                            'OPTIONAL MATCH(n)-[:R{weight:7}]->(b:P) WHERE n.v=2 ' + tail,
            'mandatory-conflict': prefix + 'MATCH(n{v:1}),(n{v:2}) RETURN n.id AS person',
        })
        self.assertEqual(result['inline'], result['where'])
        self.assertEqual(result['inline']['rows'], [[1, None], [1, None], [3, None], [3, None]])
        self.assertEqual(result['matching']['rows'],
                         [[1, 2], [1, 2], [1, 2], [1, 2], [3, None], [3, None]])
        self.assertEqual(result['after-exists'], result['after-exists-where'])
        self.assertEqual(result['after-exists']['rows'], [[1, None], [1, None]])
        self.assertEqual(result['mandatory-conflict']['rows'], [])

    def test_recursive_endpoint_conflict_and_each_step_property_map(self):
        tail = 'RETURN a.id AS person,b.id AS neighbor ORDER BY person,neighbor'
        paths = 'RETURN b.id AS neighbor,length(path) AS hops ORDER BY neighbor,hops'
        result = self.execute({
            'inline': 'MATCH(a:P{v:1}) OPTIONAL MATCH(a{v:2})-[:R*1..2 {weight:7}]->(b:P) ' + tail,
            'where': 'MATCH(a:P) WHERE a.v=1 OPTIONAL MATCH(a)-[:R*1..2 {weight:7}]->(b:P) '
                     'WHERE a.v=2 ' + tail,
            'step-map': 'MATCH(a:P{id:1})-[path:R*1..2 {weight:7}]->(b:P) ' + paths,
            'step-where': 'MATCH(a:P{id:1})-[path:R*1..2 (step,node | WHERE step.weight=7)]->(b:P) ' + paths,
            'zero-hop': 'MATCH(a:P{id:1})-[path:R*0..1 {weight:7}]->(b:P) ' + paths,
            'mandatory-conflict': 'MATCH(a:P{v:1}) MATCH(a{v:2})-[:R*0..2 {weight:7}]->(b:P) '
                                  'RETURN a.id AS person,b.id AS neighbor',
        }, commands=graph() + [
            'MATCH(a:P),(b:P) WHERE a.id=2 AND b.id=3 CREATE(a)-[:R{weight:7}]->(b)',
            'MATCH(a:P),(b:P) WHERE a.id=2 AND b.id=4 CREATE(a)-[:R{weight:9}]->(b)',
        ])
        self.assertEqual(result['inline'], result['where'])
        self.assertEqual(result['inline']['rows'], [[1, None], [3, None]])
        self.assertEqual(result['step-map'], result['step-where'])
        self.assertEqual(result['step-map']['rows'], [[2, 1], [2, 1], [3, 2], [3, 2]])
        self.assertEqual(result['zero-hop']['rows'], [[1, 0], [2, 1], [2, 1]])
        self.assertEqual(result['mandatory-conflict']['rows'], [])


if __name__ == '__main__':
    unittest.main()
