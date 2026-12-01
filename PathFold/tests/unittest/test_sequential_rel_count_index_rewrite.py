"""Executable sequential NODE/REL COUNT rewrites on tiny Hetionet-shaped bags.

The FILL definitions below reproduce actual frozen Hetionet candidates. Tests
never submit a combination plan, bindings, or a requested rewrite order. Each
compiler/runner invocation is a new process and each execution owns a disposable
tiny database. Explicit intermediate queries are also executed with rewriting
disabled, so equality does not depend on another rewrite repairing an invalid
first step. A repeated physical index is checked by count products, not merely
by its presence in a set of physical reads.
"""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml

from myscripts.index_runtime_batches import runner_environment


ROOT = Path(__file__).resolve().parents[2]
PROBE = Path(os.environ.get('PATHFOLD_METADATA_PROBE',
                           ROOT / 'build/examples/cpp/check_index_rewrites'))
RUNNER = Path(os.environ.get('NEUG_INDEX_FIXTURE_RUNNER',
    os.environ.get('NEUG_INDEX_REWRITE_FIXTURE_RUNNER',
                   ROOT / 'build/tests/unittest/index_rewrite_fixture_runner')))

# Original source: plans joint-663d53ba74b122fcdf9d (NODE+REL),
# joint-e8e39266bd04597d9cac (REL+REL), joint-659d50b456a84ebd578e
# (three applications, including two uses of the same REL index).
HASHES = {'N': '12ef7dc062123cfe', 'DD': 'ef8eefad603dadb4',
          'DG': '572fa4f3d183fa14', 'TG': 'a6b78d7b19dc81ab',
          'GD': '351bc29b0af1d9a2', 'CD': '74d92cef6bc4a2fd'}
ENDPOINTS = {'DD': ('Disease', 'Disease'), 'DG': ('Disease', 'Gene'),
             'TG': ('Disease', 'Gene'), 'GD': ('Gene', 'Disease'),
             'CD': ('Compound', 'Disease')}
COUNTS = {key: f'iv_{identity}-native_v0' for key, identity in HASHES.items()}
TABLES = {key: f'IVF_{HASHES[key]}-native_{left}_{right}'
          for key, (left, right) in ENDPOINTS.items()}
SOURCES = {
    'N': 'MATCH (n0:Disease)-[e0:TREATS_CtD]-(n1:Compound) '
         'RETURN n0.id, COUNT(*)',
    'DD': 'MATCH (n0:Disease)-[e0:UPREGULATES_DuG]-(n1:Gene) '
          'MATCH (n1:Gene)-[e1:UPREGULATES_DuG]-(n2:Disease) '
          'RETURN n0.id, n2.id, COUNT(*)',
    'DG': 'MATCH (n0:Gene)-[e0:UPREGULATES_DuG]-(n1:Disease) '
          'RETURN n1.id, n0.id, COUNT(*)',
    'TG': 'MATCH (n0:Gene)-[e0:UPREGULATES_DuG]-(n1:Disease) '
          'MATCH (n1:Disease)-[e1:TREATS_CtD]-(n2:Compound) '
          'RETURN n1.id, n0.id, COUNT(*)',
    'GD': 'MATCH (n0:Gene)-[e0:UPREGULATES_DuG]-(n1:Disease) '
          'RETURN n0.id, n1.id, COUNT(*)',
    'CD': 'MATCH (n0:Disease)-[e0:TREATS_CtD]-(n1:Compound) '
          'RETURN n1.id, n0.id, COUNT(*)',
}
BASE_EDGES = {'TREATS_CtD', 'UPREGULATES_DuG'}
ORIGINAL_PATTERN = ('MATCH (c:Compound)-[:TREATS_CtD]-(d1:Disease) '
                    'MATCH (d1)-[:UPREGULATES_DuG]-(g:Gene) '
                    'MATCH (g)-[:UPREGULATES_DuG]-(d2:Disease) ')
# An omitted stored INT64 property receives the engine's default zero. Use an
# explicitly nullable expression to exercise NULL groups and aggregate inputs.
NULLABLE_VALUE = "CASE WHEN d1.id=2 THEN CAST(NULL,'INT64') ELSE d1.group_value END"
GROUP_KEY = NULLABLE_VALUE


def value(alias, key):
    return f'{alias}.`{COUNTS[key]}`'


def relation(left, alias, key, right):
    return f'MATCH ({left})-[{alias}:`{TABLES[key]}`]->({right}) '


def filled(key):
    target = f'Disease(`{COUNTS[key]}`)' if key == 'N' else f'`{TABLES[key]}`()'
    return f'FILL {target} FROM ({SOURCES[key]});'


def candidates(keys):
    return [{'id': f'I-{HASHES[key]}-native', 'fills': [filled(key)],
             'properties': ([{'table': 'Disease', 'property': COUNTS[key]}]
                            if key == 'N' else []),
             'relations': ([] if key == 'N' else [TABLES[key]])} for key in keys]


def schema():
    vertices = []
    for i, label in enumerate(('Compound', 'Disease', 'Gene')):
        names = ['id', 'group_value'] + ([COUNTS['N']] if label == 'Disease' else [])
        vertices.append({'type_id': i, 'type_name': label, 'primary_keys': ['id'],
            'properties': [{'property_id': j, 'property_name': name,
                'property_type': {'primitive_type': 'DT_SIGNED_INT64'}}
                for j, name in enumerate(names)]})
    definitions = [('TREATS_CtD', 'Compound', 'Disease', []),
                   ('UPREGULATES_DuG', 'Disease', 'Gene', [])]
    definitions += [(TABLES[key], *ends, [COUNTS[key]]) for key, ends in ENDPOINTS.items()]
    edges = [{'type_id': i, 'type_name': name,
        'properties': [{'property_id': j, 'property_name': prop,
            'property_type': {'primitive_type': 'DT_SIGNED_INT64'}}
            for j, prop in enumerate(properties)],
        'vertex_type_pair_relations': [{'source_vertex': source,
            'destination_vertex': target, 'relation': 'MANY_TO_MANY'}]}
        for i, (name, source, target, properties) in enumerate(definitions)]
    return {'schema': {'vertex_types': vertices, 'edge_types': edges}}


def setup(case='bags'):
    commands = [f'CREATE NODE TABLE {label}(id INT64,group_value INT64' +
                (f',`{COUNTS["N"]}` INT64 DEFAULT 0' if label == 'Disease' else '') +
                ',PRIMARY KEY(id))' for label in ('Compound', 'Disease', 'Gene')]
    commands += ['CREATE REL TABLE TREATS_CtD(FROM Compound TO Disease)',
                 'CREATE REL TABLE UPREGULATES_DuG(FROM Disease TO Gene)']
    # Keep all carrier schemas present in baseline and rewritten runs. Only
    # FILL registers an index; an empty relation table is not an index.
    commands += [f'CREATE REL TABLE `{TABLES[key]}`(FROM {left} TO {right},'
                 f'`{COUNTS[key]}` INT64)' for key, (left, right) in ENDPOINTS.items()]
    if case == 'empty':
        return commands
    commands += ['CREATE (:Compound {id:1}),(:Compound {id:2}),(:Compound {id:3})',
                 'CREATE (:Gene {id:1}),(:Gene {id:2}),(:Gene {id:3})',
                 'CREATE (:Disease {id:1,group_value:7}),(:Disease {id:2}),'
                 '(:Disease {id:3,group_value:7}),(:Disease {id:4,group_value:0}),'
                 '(:Disease {id:5,group_value:-1})']
    treats = [(1, 1), (1, 1), (2, 1), (1, 2), (3, 4)]
    upregulates = [(1, 1), (1, 1), (1, 2), (2, 1), (2, 1), (2, 1),
                  (3, 2), (3, 2), (4, 3)]
    if case != 'no-treats':
        commands += [f'MATCH (a:Compound),(b:Disease) WHERE a.id={a} AND b.id={b} '
                     'CREATE (a)-[:TREATS_CtD]->(b)' for a, b in treats]
    if case != 'no-upregulates':
        commands += [f'MATCH (a:Disease),(b:Gene) WHERE a.id={a} AND b.id={b} '
                     'CREATE (a)-[:UPREGULATES_DuG]->(b)' for a, b in upregulates]
    return commands


def finish(pattern, weight=None, *, grouped=False, presence=False):
    if presence:
        pattern += f'WHERE {value("d1", "N")} > 0 '
    aggregate = 'COUNT(*)' if weight is None else f'SUM({weight})'
    if grouped:
        return pattern + f'RETURN {GROUP_KEY} AS group_value,{aggregate} AS count ORDER BY group_value'
    if weight is not None:
        aggregate = f'CASE WHEN {aggregate} IS NULL THEN 0 ELSE {aggregate} END'
    return pattern + f'RETURN {aggregate} AS count'


def pipeline(shape, *, grouped=False):
    """Return exact index set, then standalone query and built-index prefixes."""
    result = [('original', ORIGINAL_PATTERN, None, (), False)]
    if shape == 'node-rel':
        keys = ('N', 'DD')
        remaining = ('MATCH (d1:Disease)-[:UPREGULATES_DuG]-(g:Gene) '
                     'MATCH (g)-[:UPREGULATES_DuG]-(d2:Disease) ')
        derived = relation('d1:Disease', 'dd', 'DD', 'd2:Disease')
        result += [('after-node', remaining, value('d1', 'N'), ('N',), True),
                   ('after-rel', 'MATCH (c:Compound)-[:TREATS_CtD]-(d1:Disease) ' + derived,
                    value('dd', 'DD'), ('DD',), False),
                   ('after-both', derived, value('d1', 'N') + '*' + value('dd', 'DD'), keys, True)]
    elif shape == 'rel-rel':
        keys = ('TG', 'DG')
        first = relation('d1:Disease', 'tg', 'TG', 'g:Gene')
        second = relation('d2:Disease', 'dg', 'DG', 'g:Gene')
        result += [('after-first', first + 'MATCH (g)-[:UPREGULATES_DuG]-(d2:Disease) ',
                    value('tg', 'TG'), ('TG',), False),
                   ('after-both', first + second,
                    value('tg', 'TG') + '*' + value('dg', 'DG'), keys, False)]
    elif shape == 'three-rel':
        keys = ('CD', 'GD')
        first = relation('c:Compound', 'cd', 'CD', 'd1:Disease')
        second = relation('g:Gene', 'u', 'GD', 'd1:Disease')
        third = relation('g:Gene', 'v', 'GD', 'd2:Disease')
        result += [('after-first', first + 'MATCH (d1)-[:UPREGULATES_DuG]-(g:Gene) '
                    'MATCH (g)-[:UPREGULATES_DuG]-(d2:Disease) ', value('cd', 'CD'), ('CD',), False),
                   ('after-second', first + second + 'MATCH (g)-[:UPREGULATES_DuG]-(d2:Disease) ',
                    value('cd', 'CD') + '*' + value('u', 'GD'), keys, False),
                   ('after-third', first + second + third,
                    '*'.join((value('cd', 'CD'), value('u', 'GD'), value('v', 'GD'))), keys, False)]
    else:
        raise ValueError(shape)
    return keys, [(name, finish(pattern, weight, grouped=grouped, presence=presence), ready)
                  for name, pattern, weight, ready, presence in result]


class Harness:
    def execute(self, commands, queries, *, implicit):
        with tempfile.TemporaryDirectory(prefix='sequential-rel-execution-') as directory:
            folder = Path(directory)
            source, target = folder / 'input.json', folder / 'output.json'
            source.write_text(json.dumps({'commands': commands, 'queries': [
                {'id': name, 'cypher': query} for name, query in queries.items()]}))
            process = subprocess.run([str(RUNNER), str(source), str(target)],
                capture_output=True, text=True, timeout=60,
                env=runner_environment(implicit_rewrite=implicit))
            self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
            rows = {row['id']: row for row in json.loads(target.read_text())['queries']}
            for row in rows.values():
                self.assertTrue(row['ok'], row)
            return rows

    def probe(self, keys, queries):
        with tempfile.TemporaryDirectory(prefix='sequential-rel-metadata-') as directory:
            folder = Path(directory)
            (folder / 'schema.yaml').write_text(yaml.safe_dump(schema(), sort_keys=False))
            (folder / 'input.json').write_text(json.dumps({'candidates': candidates(keys),
                'queries': [{'id': name, 'cypher': query} for name, query in queries.items()]}))
            process = subprocess.run([str(PROBE), '--schema', str(folder / 'schema.yaml'),
                '--input', str(folder / 'input.json'), '--output', str(folder / 'output.json'),
                '--compile-only'], capture_output=True, text=True, timeout=60,
                env=runner_environment(implicit_rewrite=True))
            self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
            report = json.loads((folder / 'output.json').read_text())
            for flag in ('opens_database', 'executes_queries', 'executes_fills'):
                self.assertFalse(report[flag])
            result = {row['id']: row for row in report['queries']}
            for row in result.values():
                self.assertTrue(row['planned'], row)
                self.assertEqual(row['columns'], row['baseline_columns'], row)
            return result

    def same_result(self, baseline, result):
        for field in ('columns', 'types', 'rows'):
            self.assertEqual(baseline[field], result[field], (field, baseline, result))

    def assert_complete_reads(self, row, keys, *, needs_weights=True):
        relations = {read['table'] for read in row['semantic_reads'] if read['kind'] == 'relationship'}
        properties = {read.get('property') for read in row['semantic_reads'] if read['kind'] == 'property'}
        self.assertFalse(BASE_EDGES & relations, row)
        self.assertTrue({TABLES[key] for key in keys if key != 'N'}.issubset(relations), row)
        # A derived edge itself proves that the pair exists. A duplicate-
        # insensitive aggregate does not need its multiplicity column.
        weighted_keys = keys if needs_weights else [key for key in keys if key == 'N']
        self.assertTrue({COUNTS[key] for key in weighted_keys}.issubset(properties), row)


@unittest.skipUnless(PROBE.is_file(), 'Build check_index_rewrites')
class SequentialRelMetadataTests(Harness, unittest.TestCase):
    def test_original_and_fresh_intermediates_consume_remaining_regions(self):
        for shape in ('node-rel', 'rel-rel', 'three-rel'):
            for grouped in (False, True):
                with self.subTest(shape=shape, grouped=grouped):
                    keys, stages = pipeline(shape, grouped=grouped)
                    rows = self.probe(keys, {name: query for name, query, _ in stages})
                    for name, row in rows.items():
                        self.assert_complete_reads(row, keys)
                        if name != stages[-1][0]:
                            before = {read['table'] for read in row['baseline_semantic_reads']
                                      if read['kind'] == 'relationship'}
                            self.assertTrue(before & BASE_EDGES, (name, row))
                            # The final fresh step can use the same physical
                            # carrier already present in its input. A set of
                            # newly introduced reads then stays empty even
                            # though the remaining source binding is replaced.


@unittest.skipUnless(RUNNER.is_file() and PROBE.is_file(), 'Build index fixture runner and metadata probe')
class SequentialRelExecutionTests(Harness, unittest.TestCase):
    def test_nullable_group_keys_do_not_merge_with_zero_minus_one_or_empty_string(self):
        commands = ['CREATE NODE TABLE Item(id INT64,PRIMARY KEY(id))',
                    'CREATE (:Item {id:1}),(:Item {id:2}),(:Item {id:3}),(:Item {id:4})']
        queries = {
            'zero': "MATCH (n:Item) RETURN CASE WHEN n.id=1 THEN CAST(NULL,'INT64') "
                    'ELSE 0 END AS k, COUNT(*) AS count ORDER BY k',
            'minus-one': "MATCH (n:Item) RETURN CASE WHEN n.id=1 THEN CAST(NULL,'INT32') "
                         "ELSE CAST(-1,'INT32') END AS k, COUNT(*) AS count ORDER BY k",
            'composite': "MATCH (n:Item) RETURN CASE WHEN n.id=1 THEN CAST(NULL,'INT32') "
                         "ELSE CAST(-1,'INT32') END AS a, "
                         "CASE WHEN n.id=2 THEN CAST(NULL,'INT32') ELSE CAST(-1,'INT32') END AS b, "
                         'COUNT(*) AS count ORDER BY a,b',
            'empty-string': "MATCH (n:Item) RETURN CASE WHEN n.id=1 THEN CAST(NULL,'STRING') "
                            "ELSE '' END AS k, COUNT(*) AS count ORDER BY k",
        }
        expected = {'zero': {(None, 1), (0, 3)}, 'minus-one': {(None, 1), (-1, 3)},
                    'composite': {(None, -1, 1), (-1, None, 1), (-1, -1, 2)},
                    'empty-string': {(None, 1), ('', 3)}}
        for implicit in (False, True):
            for name, result in self.execute(commands, queries, implicit=implicit).items():
                with self.subTest(implicit=implicit, query=name):
                    self.assertEqual({tuple(row) for row in result['rows']}, expected[name])

    def check_pipeline(self, shape, case):
        for grouped in (False, True):
            keys, stages = pipeline(shape, grouped=grouped)
            original = stages[0][1]
            baseline = self.execute(setup(case), {'original': original}, implicit=False)['original']
            if not grouped:
                # 3*(2*5+1*3) + 1*(3*5) + 1*(1*1) = 55.
                self.assertEqual(baseline['rows'], [[55 if case == 'bags' else 0]])
            elif case != 'bags':
                self.assertEqual(baseline['rows'], [])
            else:
                self.assertEqual({tuple(row) for row in baseline['rows']}, {(7, 39), (None, 15), (0, 1)})
            for name, query, ready in stages[1:]:
                with self.subTest(shape=shape, case=case, grouped=grouped, stage=name):
                    # Build only indexes needed to execute this intermediate;
                    # no later index or rewrite is allowed to make it valid.
                    direct = self.execute(setup(case) + [filled(key) for key in ready],
                                          {name: query}, implicit=False)[name]
                    self.same_result(baseline, direct)
            rewritten = self.execute(setup(case) + [filled(key) for key in keys],
                {name: query for name, query, _ in stages}, implicit=True)
            for name, result in rewritten.items():
                with self.subTest(shape=shape, case=case, grouped=grouped, rewritten=name):
                    self.same_result(baseline, result)

    def test_real_node_rel_plan_parallel_and_missing_regions(self):
        for case in ('bags', 'no-treats', 'no-upregulates', 'empty'):
            self.check_pipeline('node-rel', case)

    def test_real_rel_rel_plan_parallel_and_missing_regions(self):
        for case in ('bags', 'no-treats', 'no-upregulates', 'empty'):
            self.check_pipeline('rel-rel', case)

    def test_real_three_component_plan_reuses_rel_index_with_distinct_bindings(self):
        for case in ('bags', 'no-treats', 'no-upregulates', 'empty'):
            self.check_pipeline('three-rel', case)

    def test_same_pair_two_source_occurrences_require_squared_count(self):
        base = ('MATCH (d1:Disease)-[:UPREGULATES_DuG]-(g:Gene) '
                'MATCH (d1)-[:UPREGULATES_DuG]-(g) ')
        first = relation('d1:Disease', 'x', 'DG', 'g:Gene')
        queries = {'original': finish(base),
            'after-first': finish(first + 'MATCH (d1)-[:UPREGULATES_DuG]-(g) ', value('x', 'DG')),
            'after-both': finish(first + relation('d1', 'y', 'DG', 'g'),
                                 value('x', 'DG') + '*' + value('y', 'DG'))}
        baseline = self.execute(setup(), {'original': queries['original']}, implicit=False)['original']
        # Two occurrences may choose the same physical edge. Parallel bags
        # require 2^2 + 1^2 + 3^2 + 2^2 + 1^2, not merely one count per pair.
        self.assertEqual(baseline['rows'], [[19]])
        for implicit in (False, True):
            results = self.execute(setup() + [filled('DG')], queries, implicit=implicit)
            for result in results.values():
                self.same_result(baseline, result)
        for row in self.probe(('DG',), queries).values():
            self.assert_complete_reads(row, ('DG',))

    def test_retained_nullable_sum_zero_and_signed_weights_with_rel_count(self):
        queries = {
            'nullable': ORIGINAL_PATTERN + f'RETURN SUM({NULLABLE_VALUE}) AS count',
            'count-nullable': ORIGINAL_PATTERN + f'RETURN COUNT({NULLABLE_VALUE}) AS count',
            'count-distinct': ORIGINAL_PATTERN + f'RETURN COUNT(DISTINCT {NULLABLE_VALUE}) AS count',
            'min-distinct': ORIGINAL_PATTERN + f'RETURN MIN(DISTINCT {NULLABLE_VALUE}) AS count',
            'max-distinct': ORIGINAL_PATTERN + f'RETURN MAX(DISTINCT {NULLABLE_VALUE}) AS count',
            'all-null': ORIGINAL_PATTERN + f'WHERE d1.id=2 RETURN SUM({NULLABLE_VALUE}) AS count',
            'zero': ORIGINAL_PATTERN + f'WHERE d1.id=4 RETURN SUM({NULLABLE_VALUE}) AS count',
            'signed': ORIGINAL_PATTERN + f'RETURN SUM(({NULLABLE_VALUE})-10) AS count',
            'grouped': ORIGINAL_PATTERN + f'RETURN {GROUP_KEY} AS group_value,'
                       f'SUM({NULLABLE_VALUE}) AS count ORDER BY group_value',
            'missing-group': ORIGINAL_PATTERN + 'WHERE d1.id=5 '
                             'RETURN d1.group_value AS group_value,SUM(d1.group_value) AS count',
        }
        baseline = self.execute(setup(), queries, implicit=False)
        self.assertEqual(baseline['nullable']['rows'], [[273]])
        self.assertEqual(baseline['count-nullable']['rows'], [[40]])
        self.assertEqual(baseline['count-distinct']['rows'], [[2]])
        self.assertEqual(baseline['min-distinct']['rows'], [[0]])
        self.assertEqual(baseline['max-distinct']['rows'], [[7]])
        self.assertEqual(baseline['all-null']['rows'], [[None]])
        self.assertEqual(baseline['zero']['rows'], [[0]])
        self.assertEqual(baseline['signed']['rows'], [[-127]])
        self.assertEqual(baseline['missing-group']['rows'], [])
        for keys in (('N', 'DD'), ('TG', 'DG')):
            with self.subTest(indexes=keys):
                rewritten = self.execute(setup() + [filled(key) for key in keys], queries, implicit=True)
                for name, result in rewritten.items():
                    self.same_result(baseline[name], result)
                for name, row in self.probe(keys, queries).items():
                    self.assert_complete_reads(row, keys, needs_weights=name not in {
                        'count-distinct', 'min-distinct', 'max-distinct'})


if __name__ == '__main__':
    unittest.main()
