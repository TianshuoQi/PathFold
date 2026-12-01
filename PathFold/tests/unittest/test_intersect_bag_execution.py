"""Cyclic COUNT must retain join keys and multiply parallel-edge bindings."""
from collections import Counter
from itertools import product
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from myscripts.index_runtime_batches import runner_environment

RUNNER = Path(os.environ.get('NEUG_INDEX_FIXTURE_RUNNER',
    Path(__file__).resolve().parents[2] / 'build/tests/unittest/index_rewrite_fixture_runner'))


@unittest.skipUnless(RUNNER.is_file(), 'build index_rewrite_fixture_runner first')
class IntersectBagExecution(unittest.TestCase):
    def test_cyclic_count_preserves_parallel_edges_and_unprojected_join_keys(self):
        nodes = {'Person': [1,2,3,4,5], 'City': [11,12,13], 'Country': [21,22]}
        types = [('knows','Person','Person'), ('located','Person','City'), ('part','City','Country')]
        edges = {'knows': [(1,2),(1,2),(2,3),(2,3),(2,3),(1,3),(3,4),(4,5),(3,5)],
                 'located': [(1,11),(1,11),(2,11),(2,12),(3,12),(4,13),(5,13)],
                 'part': [(11,21),(12,21),(12,21),(13,22)]}
        query = ('MATCH (p2:Person)-[:located]->(c2:City)-[:part]->(d:Country), '
                 '(d)<-[:part]-(c1:City)<-[:located]-(p1:Person)-[:knows]-(p2)'
                 '-[:knows]-(p3:Person)-[:located]->(c3:City)-[:part]->(d), '
                 '(p3)-[:knows]-(p1) ')
        predicates = {'all': ('', lambda a,b,c: True),
                      'pinned': ('WHERE p1.id = 1 ', lambda a,b,c: a == 1),
                      'ordered': ('WHERE p1.id < p2.id AND p2.id < p3.id ', lambda a,b,c: a < b < c)}
        knows = Counter()
        for a,b in edges['knows']:
            knows[a,b] += 1
            knows[b,a] += 1
        located, part = Counter(edges['located']), Counter(edges['part'])
        country = {(p,d):sum(located[p,c] * part[c,d] for c in nodes['City'])
                   for p,d in product(nodes['Person'],nodes['Country'])}
        expected = {key: sum(knows[a,b] * knows[b,c] * knows[c,a] * country[a,d] * country[b,d] * country[c,d]
                            for a,b,c,d in product(nodes['Person'],nodes['Person'],nodes['Person'],nodes['Country'])
                            if accept(a,b,c)) for key,(_,accept) in predicates.items()}
        self.assertEqual(expected, {'all':432, 'pinned':144, 'ordered':72})
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for mode in ('populated', 'empty_edges', 'empty_vertices', 'empty_country'):
                empty = mode != 'populated'
                commands = [f'CREATE NODE TABLE {label}(id INT64 PRIMARY KEY)' for label in nodes]
                commands += [f'CREATE REL TABLE {name}(FROM {src} TO {dst})' for name,src,dst in types]
                if mode != 'empty_vertices':
                    commands += ['CREATE ' + ','.join(f'(:{label} {{id:{i}}})' for i in values)
                                 for label,values in nodes.items()
                                 if mode != 'empty_country' or label != 'Country']
                if mode in ('populated', 'empty_country'):
                    for name,src,dst in types:
                        commands += [f'MATCH (a:{src} {{id:{a}}}), (b:{dst} {{id:{b}}}) CREATE (a)-[:{name}]->(b)' for a,b in edges[name]]
                request = {'commands':commands,'queries':[{'id':key,'cypher':query + predicate + 'RETURN count(*) AS n'}
                           for key,(predicate,_) in predicates.items()]}
                (root/'input.json').write_text(json.dumps(request))
                proc = subprocess.run([str(RUNNER),str(root/'input.json'),str(root/'output.json')],
                    env=runner_environment(implicit_rewrite=False),text=True,capture_output=True,timeout=120)
                self.assertEqual(proc.returncode,0,proc.stderr)
                output = json.loads((root/'output.json').read_text())['queries']
                self.assertEqual(len(output),3)
                for row in output:
                    with self.subTest(mode=mode,query=row['id']):
                        self.assertTrue(row['ok'],row)
                        self.assertEqual(row['rows'],[[0 if empty else expected[row['id']]]])


if __name__ == '__main__':
    unittest.main()
