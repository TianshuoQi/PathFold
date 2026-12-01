"""Sparse existing edges cannot store results for absent endpoint pairs."""
import copy
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml

from myscripts.index_candidate_refinements import assign_candidate_ids
from myscripts.index_native_materialization import native_realizations
from myscripts.index_runtime_batches import runner_environment
from myscripts.rewrite_index_query import render_query
from selection.ldbc_generated_experiment import require_existing_carrier_domain

ROOT = Path(__file__).resolve().parents[2]
ENGINE = Path(os.environ.get('NEUG_ENUMERATION_ENGINE', ROOT / 'build/examples/cpp/enumerate_bi_history'))
RUNNER = Path(os.environ.get('NEUG_REWRITE_FIXTURE', ROOT / 'build/tests/unittest/index_rewrite_fixture_runner'))
NONFRIEND = ('MATCH(a:PERSON)-[:KNOWS]-(m:PERSON)-[:KNOWS]-(b:PERSON) '
             'WHERE a <> b AND NOT (a)-[:KNOWS]-(b) '
             'RETURN a.id AS firstId,b.id AS secondId,count(DISTINCT m) AS n ORDER BY firstId,secondId')
ON_CARRIER = ('MATCH(a:PERSON)-[:KNOWS]->(b:PERSON) '
              'OPTIONAL MATCH(a)-[:KNOWS]-(m:PERSON)-[:KNOWS]-(b) '
              'RETURN a.id AS firstId,b.id AS secondId,count(DISTINCT m) AS n ORDER BY firstId,secondId')
GRAPH = ['CREATE NODE TABLE PERSON(id INT64 PRIMARY KEY)',
         'CREATE REL TABLE KNOWS(FROM PERSON TO PERSON)',
         'CREATE(:PERSON{id:1}),(:PERSON{id:2}),(:PERSON{id:3})',
         'MATCH(a:PERSON),(b:PERSON) WHERE (a.id=1 AND b.id=3) OR '
         '(a.id=2 AND b.id=3) CREATE(a)-[:KNOWS]->(b)']


@unittest.skipUnless(ENGINE.is_file() and RUNNER.is_file(), 'Build enumerator and execution fixture runner')
class ExistingCarrierDomainExecution(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory(prefix='neug-carrier-domain-')
        self.addCleanup(self.folder.cleanup)
        self.path = Path(self.folder.name)
        schema = {'schema': {'vertex_types': [dict(type_id=0, type_name='PERSON',
            primary_keys=['id'], properties=[dict(property_id=0, property_name='id',
                property_type=dict(primitive_type='DT_SIGNED_INT64'))])],
            'edge_types': [dict(type_id=0, type_name='KNOWS', properties=[],
                vertex_type_pair_relations=[dict(source_vertex='PERSON',
                    destination_vertex='PERSON', relation='MANY_TO_MANY')])]}}
        (self.path / 'schema.yaml').write_text(yaml.safe_dump(schema))
        carrier = dict(source_labels=['PERSON'], destination_labels=['PERSON'],
            unique_key=True, preserves_null=True, preserves_group_presence=True)
        self.job = dict(schema=str(self.path / 'schema.yaml'),
            constraints=dict(relationships=[dict(types=['KNOWS'], unique_endpoints=True)]),
            limits=dict(path=2, columns=2, local=64, views=1, max_generated=2048,
                max_combinations=4096, complete=True, prefixes=True),
            carriers=[dict(carrier, kind='edge', relationship_type='KNOWS', covers_all_keys=False),
                      dict(carrier, kind='derived_edge', relationship_type='SUMMARY', covers_all_keys=True)],
            queries=[dict(id='nonfriend', cypher=NONFRIEND, parameter_types={}),
                     dict(id='carrier', cypher=ON_CARRIER, parameter_types={})])
        require_existing_carrier_domain(self.job)
        (self.path / 'enumerate-input.json').write_text(json.dumps(self.job))
        result = subprocess.run([str(ENGINE), str(self.path / 'enumerate-input.json'),
            str(self.path / 'enumerate-output.json')], capture_output=True, text=True,
            env=runner_environment(), timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        enumeration = assign_candidate_ids(json.loads((self.path / 'enumerate-output.json').read_text()))
        self.native, self.accesses, self.builds, self.failures = native_realizations(enumeration, {'PERSON': 'id'})
        self.candidates = {c['id']: c for c in self.native['candidates']}

    def execute(self, name, commands, query):
        source, target = self.path / (name + '-input.json'), self.path / (name + '-output.json')
        source.write_text(json.dumps(dict(commands=commands, queries=[dict(id='result', cypher=query)])))
        result = subprocess.run([str(RUNNER), str(source), str(target)], capture_output=True,
            text=True, env=runner_environment(implicit_rewrite=False), timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        row = json.loads(target.read_text())['queries'][0]
        self.assertTrue(row['ok'], row)
        return {field: row[field] for field in ('rows', 'columns', 'types')}

    def compare(self, owner, query, kind, expected):
        uses = [u for u in self.native['uses'] if u['source'].startswith(owner + '/')]
        if owner == 'nonfriend':
            self.assertTrue(uses)
            self.assertFalse(any(self.candidates[c]['storage']['kind'] == 'edge'
                                 for u in uses for c in u['candidate_ids']))
        choices = []
        for use in uses:
            if len(use['candidate_ids']) != 1:
                continue
            cid, = use['candidate_ids']
            candidate = self.candidates[cid]
            if (cid in self.failures or candidate['storage']['kind'] != kind or
                    candidate['kind'] != 1 or len(candidate['keys']) != 2 or
                    not any(c.get('kind') == 8 for c in candidate['columns'])):
                continue
            use = copy.deepcopy(use)
            use['query_part'] = self.native['query_parts'][use['source']]
            rendered = render_query(query, [use], self.accesses, self.candidates)
            if rendered['status'] == 'rewritten':
                choices.append((cid, rendered['cypher']))
        self.assertTrue(choices, 'Expected a complete materializable distinct-count alternative')
        cid, rewritten = choices[0]
        baseline = self.execute('baseline', GRAPH, query)
        actual = self.execute('indexed', GRAPH + self.builds[cid]['commands'], rewritten)
        self.assertEqual(baseline['rows'], expected)
        self.assertEqual(actual, baseline)

    def test_absent_pairs_use_derived_storage_and_keep_both_nonfriend_rows(self):
        self.compare('nonfriend', NONFRIEND, 'derived_edge', [[1, 2, 1], [2, 1, 1]])

    def test_mandatory_carrier_keeps_existing_edge_option_and_empty_groups(self):
        self.compare('carrier', ON_CARRIER, 'edge', [[1, 3, 0], [2, 3, 0]])


if __name__ == '__main__':
    unittest.main()
