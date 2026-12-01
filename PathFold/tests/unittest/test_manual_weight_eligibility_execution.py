"""Manual BI15 reply counts need root/forum participation, not uniqueness alone."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from myscripts.manual_index_catalog import make_catalog, TEMPLATE_ROOT
from myscripts.index_runtime_batches import runner_environment
from myscripts.index_candidate_refinements import assign_candidate_ids
from myscripts.index_native_materialization import native_realizations
from myscripts.automatic_index_pipeline import materialized_source_consumer

ROOT = Path(__file__).resolve().parents[2]
RUNNER = ROOT / 'build/tests/unittest/index_rewrite_fixture_runner'
ENGINE = ROOT / 'build/examples/cpp/enumerate_bi_history'


@unittest.skipUnless(RUNNER.is_file() and ENGINE.is_file(), 'Build enumeration and execution fixture runners')
class ManualWeightEligibilityExecutionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Generate only from the original parameter-independent producer. The
        # corrected manual FILL is never an input to candidate generation.
        manifest = json.loads((TEMPLATE_ROOT / 'enumeration/manifest-with-provenance.json').read_text())
        source_spec = manifest['computation_sources']['bi15-weight']
        producer = {'id': 'original-weight-producer', 'role': 'computation_source',
                    'cypher': (TEMPLATE_ROOT / source_spec['file']).read_text(),
                    'parameter_types': {}, 'computation_source_spec': source_spec}
        job = json.loads((TEMPLATE_ROOT / 'enumeration/coverage-config.json').read_text())
        job['schema'] = str(ROOT / 'tests/resources/ldbc/configs/graph-bi.yaml')
        job['limits'].update(prefixes=True, views=1)
        job['carriers'].append({'kind': 'edge', 'source_labels': ['PERSON'], 'destination_labels': ['PERSON'],
                                'relationship_type': 'KNOWS', 'unique_key': True, 'covers_all_keys': False,
                                'preserves_null': True, 'preserves_group_presence': True})
        job['queries'] = [producer]
        with tempfile.TemporaryDirectory() as temporary:
            source, output = Path(temporary) / 'input.json', Path(temporary) / 'output.json'
            source.write_text(json.dumps(job))
            result = subprocess.run([str(ENGINE), str(source), str(output)], capture_output=True,
                                    text=True, timeout=60, env=runner_environment())
            if result.returncode:
                raise AssertionError(result.stdout + result.stderr)
            enumeration = assign_candidate_ids(json.loads(output.read_text()))
        native, accesses, builds, _ = native_realizations(enumeration,
            {label: 'id' for label in ('PERSON', 'COMMENT', 'POST', 'FORUM')})
        candidate = next(c for c in native['candidates'] if c['kind'] == 5 and
                         c['storage']['kind'] == 'edge' and len(c['columns']) == 1 and
                         c['columns'][0]['type'] == 'DOUBLE' and '1.0 / (w + 1.0)' in c['source_query'])
        cid = candidate['id']
        use = next(u for u in native['uses'] if u.get('scope') == 'prefix' and
                   u['candidate_ids'] == [cid] and u.get('replaced_through_part') == 1)
        consumer = {'id': 'weight-request', 'cypher': (TEMPLATE_ROOT / 'bi15a/baseline.cypher').read_text()
                    .replace('{}', '$person1Id', 1).replace('{}', '$person2Id', 1)}
        rendered = materialized_source_consumer(native, consumer, {producer['id']: [use]},
                                               {cid: candidate}, accesses, [producer['id']])
        cls.automatic_query = rendered['cypher']
        cls.automatic_property = accesses[cid]['value_properties'][0]
        cls.automatic_builds = builds[cid]['commands']

    def compare(self, has_container):
        commands = [
            'CREATE NODE TABLE PERSON(id INT64,PRIMARY KEY(id))',
            'CREATE NODE TABLE COMMENT(id INT64,PRIMARY KEY(id))',
            'CREATE NODE TABLE POST(id INT64,PRIMARY KEY(id))',
            'CREATE NODE TABLE FORUM(id INT64,PRIMARY KEY(id))',
            'CREATE REL TABLE KNOWS(FROM PERSON TO PERSON,weight DOUBLE DEFAULT 1.0)',
            'CREATE REL TABLE HASCREATOR(FROM COMMENT TO PERSON,FROM POST TO PERSON)',
            'CREATE REL TABLE REPLYOF(FROM COMMENT TO COMMENT,FROM COMMENT TO POST)',
            'CREATE REL TABLE CONTAINEROF(FROM FORUM TO POST)',
            'CREATE(:PERSON {id:1}),(:PERSON {id:2}),(:COMMENT {id:20}),(:POST {id:10}),(:FORUM {id:30})',
            'MATCH(a:PERSON),(b:PERSON) WHERE a.id=1 AND b.id=2 CREATE(a)-[:KNOWS]->(b)',
            'MATCH(c:COMMENT),(p:PERSON) WHERE p.id=1 CREATE(c)-[:HASCREATOR]->(p)',
            'MATCH(m:POST),(p:PERSON) WHERE p.id=2 CREATE(m)-[:HASCREATOR]->(p)',
            'MATCH(c:COMMENT),(p:POST) CREATE(c)-[:REPLYOF]->(p)',
        ]
        if has_container:
            commands.append('MATCH(f:FORUM),(p:POST) CREATE(f)-[:CONTAINEROF]->(p)')
        commands.append((TEMPLATE_ROOT / 'bi15a/baseline_weight.cypher').read_text())
        units = {c['id']: c for c in make_catalog()['candidates']}
        for identifier in ('M-knows_reply_fwd', 'M-knows_reply_rev'):
            commands.extend(units[identifier]['schema_statements'])
            commands.append(units[identifier]['build_statement'])
        weight = units['M-knows_bi15_weight']
        legacy = weight['semantic_corrections'][0]['original_build_statement']
        commands.append('ALTER TABLE KNOWS ADD bi15_legacy_weight DOUBLE DEFAULT 1.0')
        commands.append(legacy.replace('KNOWS(bi15_weight)', 'KNOWS(bi15_legacy_weight)'))
        commands.extend(weight['schema_statements'])
        commands.append(weight['build_statement'])
        commands.extend(self.automatic_builds)
        baseline = (TEMPLATE_ROOT / 'bi15a/baseline.cypher').read_text().replace('{}', '$person1Id', 1).replace('{}', '$person2Id', 1)
        manual = baseline.replace('WSHORTEST(weight)', 'WSHORTEST(bi15_weight)')
        queries = [{'id': 'weights', 'cypher': 'MATCH(a:PERSON)-[k:KNOWS]->(b:PERSON) RETURN k.weight,k.bi15_legacy_weight,k.bi15_weight'},
                   {'id': 'baseline', 'cypher': baseline}, {'id': 'manual', 'cypher': manual},
                   {'id': 'automatic', 'cypher': self.automatic_query},
                   {'id': 'legacy', 'cypher': baseline.replace('WSHORTEST(weight)', 'WSHORTEST(bi15_legacy_weight)')}]
        for query in queries[1:]:
            query['parameters'] = {'person1Id': 1, 'person2Id': 2}
            query['parameter_types'] = {'person1Id': 'INT64', 'person2Id': 'INT64'}
        for arm, property_name in [('baseline', 'weight'), ('manual', 'bi15_weight'),
                                   ('automatic', self.automatic_property)]:
            queries.append({'id': arm + '-domain', 'cypher':
                'MATCH(a:PERSON)-[k:KNOWS]->(b:PERSON) RETURN a.id AS sourceId,b.id AS targetId,k.`' +
                property_name + '` AS weight ORDER BY sourceId,targetId'})
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            source, output = folder / 'input.json', folder / 'output.json'
            source.write_text(json.dumps({'commands': commands, 'queries': queries}))
            result = subprocess.run([str(RUNNER), str(source), str(output)], capture_output=True,
                                    text=True, timeout=45, env=runner_environment())
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            rows = {q['id']: q for q in json.loads(output.read_text())['queries']}
        self.assertTrue(all(q['ok'] for q in rows.values()), rows)
        for mode in ('manual', 'automatic'):
            for suffix in ('', '-domain'):
                for field in ('rows', 'columns', 'types'):
                    self.assertEqual(rows['baseline' + suffix][field], rows[mode + suffix][field],
                                     (mode, suffix, field))
        return rows

    def test_unique_root_without_forum_is_a_complete_plan_counterexample(self):
        # Both graphs obey finite, unique reply roots and at-most-one container.
        # The absent container is allowed by those declarations, yet changes w.
        rows = self.compare(False)
        self.assertEqual(rows['weights']['rows'], [[1.0, 0.5, 1.0]])
        self.assertEqual(rows['baseline']['rows'], [[1.0]])
        self.assertEqual(rows['legacy']['rows'], [[0.5]])
        self.assertEqual(rows['manual']['rows'], rows['baseline']['rows'])

    def test_participating_unique_container_closes_this_counterexample(self):
        rows = self.compare(True)
        self.assertEqual(rows['weights']['rows'], [[0.5, 0.5, 0.5]])
        self.assertEqual(rows['baseline']['rows'], rows['manual']['rows'])


if __name__ == '__main__':
    unittest.main()
