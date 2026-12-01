"""Execute native FILL plus newly generated COUNT reads on adversarial bags."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from myscripts.index_cross_query_count_reuse import augment_count_reuse
from myscripts.index_native_materialization import native_realizations
from myscripts.index_runtime_batches import runner_environment
from myscripts.rewrite_index_query import render_query_variants
from selection.tests.test_cross_query_count_reuse import fixture, count_bag


ROOT = Path(__file__).resolve().parents[2]
RUNNER = Path(os.environ.get('NEUG_INDEX_FIXTURE_RUNNER',
    ROOT / 'build/tests/unittest/index_rewrite_fixture_runner'))


@unittest.skipUnless(RUNNER.is_file(), 'Build index_rewrite_fixture_runner')
class CrossQueryCountReuseExecution(unittest.TestCase):
    def compare(self, name, source_nodes, source_edges, keys, query_specs, primary_keys,
                relation_schema, vertices, physical_edges):
        original, _ = fixture(source_nodes, source_edges, keys, query_specs)
        for node in original['input']['schema']['schema']['vertex_types']:
            node['primary_keys'] = [primary_keys[node['type_name']]]
        for part in original['query_parts'].values():
            for node in part['nodes']:
                node['primary_key'] = primary_keys[node['labels'][0]]
        # Exercise canonical comma-separated source patterns and in-memory
        # tuple branch labels, not only JSON-roundtripped lists.
        original['candidates'][0]['source_query'] = original['candidates'][0]['source_query'].replace(
            '\nMATCH ', ', ')
        original['candidates'][0]['storage']['scalar_types'] = ['BOOL', 'INT64', 'STRING']
        native, accesses, builds, rejected = native_realizations(original, primary_keys)
        self.assertEqual(rejected, {})
        augmented = augment_count_reuse(native, builds)
        self.assertEqual(augmented['cross_query_count_reuse']['checked_count_candidates'], 1)
        self.assertGreater(len(augmented['uses']), 0)
        commands = [f'CREATE NODE TABLE `{label}`(`{key}` INT64 PRIMARY KEY)'
                    for label, key in primary_keys.items()]
        commands += [f'CREATE REL TABLE `{rel}`(FROM `{left}` TO `{right}`)'
                     for rel, (left, right) in relation_schema.items()]
        for label, identities in vertices.items():
            if identities:
                commands.append('CREATE ' + ','.join(
                    f'(:`{label}`{{`{primary_keys[label]}`:{value}}})' for value in identities))
        for source, destination, relationship in physical_edges:
            left, right = relation_schema[relationship]
            commands.append(f'MATCH(a:`{left}`{{`{primary_keys[left]}`:{source}}}),'
                            f'(b:`{right}`{{`{primary_keys[right]}`:{destination}}}) '
                            f'CREATE(a)-[:`{relationship}`]->(b)')
        for build in builds.values():
            commands += build['commands']
        candidates = {row['id']: row for row in augmented['candidates']}
        queries, expected = [], {}
        for query, spec in zip(augmented['input']['queries'], query_specs):
            qid, nodes, pattern, _ = spec
            answer = sum(count_bag(nodes, pattern, vertices, physical_edges).values())
            queries.append(dict(id=qid, cypher=query['cypher']))
            expected[qid] = [[answer]]
            matches = [use for use in augmented['uses'] if use['source'] == qid + '/0/0']
            self.assertGreater(len(matches), 0)
            for index, use in enumerate(matches):
                use = dict(use, query_part=augmented['query_parts'][use['source']])
                for variant, rewrite in enumerate(render_query_variants(query['cypher'], [use], accesses,
                        candidates, output_columns=[{'name': 'count'}])):
                    self.assertEqual(rewrite['status'], 'rewritten', rewrite)
                    identifier = f'{qid}/use-{index}/variant-{variant}'
                    queries.append(dict(id=identifier, cypher=rewrite['cypher']))
                    expected[identifier] = [[answer]]
        with tempfile.TemporaryDirectory() as temporary:
            evidence = os.environ.get('NEUG_COUNT_REUSE_EVIDENCE')
            directory = Path(evidence) / name if evidence else Path(temporary)
            directory.mkdir(parents=True, exist_ok=True)
            source, output = directory / 'input.json', directory / 'output.json'
            source.write_text(json.dumps(dict(commands=commands, queries=queries), indent=2))
            process = subprocess.run([str(RUNNER), str(source), str(output)], capture_output=True,
                text=True, timeout=60, env=runner_environment(implicit_rewrite=False))
            (directory / 'run.log').write_text(process.stdout + process.stderr)
            self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
            result = json.loads(output.read_text())
            self.assertTrue(all(row['ok'] for row in result['queries']), result)
            self.assertEqual({row['id']: row['rows'] for row in result['queries']}, expected)

    def test_non_id_typed_keys_parallel_edges_and_same_index_read_twice(self):
        specs = [('short', {'p': 'P', 'x': 'M'}, [('p', 'x', 'R', True)], 7),
                 ('twice', {'p': 'P', 'x': 'M', 'y': 'M'},
                  [('p', 'x', 'R', True), ('p', 'y', 'R', True)], 11)]
        graphs = [('empty', {'P': [], 'M': []}, []),
                  ('isolated', {'P': [1, 2], 'M': [1, 2]}, []),
                  ('parallel', {'P': [1, 2, 3], 'M': [1, 2]},
                   [(1, 1, 'R'), (1, 1, 'R'), (1, 2, 'R'), (2, 2, 'R')])]
        for name, vertices, edges in graphs:
            with self.subTest(name=name):
                self.compare('typed-' + name, {'n': 'P', 'm': 'M'}, [('n', 'm', 'R', True)],
                    ['n'], specs, {'P': 'PersonId', 'M': 'MessageId'}, {'R': ('P', 'M')}, vertices, edges)

    def test_ordered_pair_reads_preserve_direction_self_loops_and_equal_values(self):
        specs = [('short', {'p': 'P', 'q': 'P'}, [('p', 'q', 'R', True)], 1),
                 ('twice', {'p': 'P', 'q': 'P'},
                  [('p', 'q', 'R', True), ('p', 'q', 'R', True)], 1),
                 ('reverse_chain', {'p': 'P', 'q': 'P', 'r': 'P'},
                  [('q', 'p', 'R', True), ('r', 'q', 'R', True)], 1)]
        for name, vertices, edges in [('empty', {'P': []}, []), ('isolated', {'P': [1, 2]}, []),
                ('parallel', {'P': [1, 2, 3]},
                 [(1, 1, 'R'), (1, 1, 'R'), (1, 2, 'R'), (1, 2, 'R'), (2, 1, 'R')])]:
            with self.subTest(name=name):
                self.compare('pair-' + name, {'n': 'P', 'm': 'P'}, [('n', 'm', 'R', True)],
                    ['n', 'm'], specs, {'P': 'PersonId'}, {'R': ('P', 'P')}, vertices, edges)

    def test_comma_source_repeated_edge_occurrences_and_undirected_multiplicity(self):
        for directed in (False, True):
            pattern = [('n', 'm', 'R', directed)] * 2
            specs = [('twice', {'p': 'P', 'q': 'P'}, [('p', 'q', 'R', directed)] * 2, 1)]
            for name, vertices, edges in [('empty', {'P': []}, []), ('isolated', {'P': [1, 2]}, []),
                    ('parallel', {'P': [1, 2]}, [(1, 1, 'R'), (1, 1, 'R'), (2, 2, 'R'), (1, 2, 'R')])]:
                with self.subTest(directed=directed, name=name):
                    self.compare(f'repeated-{directed}-{name}', {'n': 'P', 'm': 'P'}, pattern, ['n', 'm'], specs,
                        {'P': 'PersonId'}, {'R': ('P', 'P')}, vertices, edges)


if __name__ == '__main__':
    unittest.main()
