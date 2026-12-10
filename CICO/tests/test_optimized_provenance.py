"""Unit checks for the executable optimized-query provenance report."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
import sys  # noqa: E402

sys.path[:0] = [str(Path(__file__).resolve().parent), str(ROOT)]
import optimized_provenance as P  # noqa: E402


class FakeMiddleware:
    def __init__(self, cypher):
        self.cypher = cypher

    def execute(self, source, parameters=None):
        return SimpleNamespace(
            rewritten=True,
            cypher=self.cypher,
            indexes=['Person(amount,count)'],
            specialized=[],
            reason='rewritten',
        )

    def __enter__(self):
        return self

    def __exit__(self, *error):
        return False


class FakeTarget:
    def __init__(self, generated_rows=None, generated_error=None):
        self.generated_rows = generated_rows
        self.generated_error = generated_error
        self.calls = []

    def query(self, text, parameters):
        self.calls.append((text, parameters))
        if 'generated' in text:
            if self.generated_error:
                raise RuntimeError(self.generated_error)
            return ['value'], self.generated_rows
        return ['value'], [[parameters.get('id', parameters.get('quantity', 0))]]


class ExecutableProvenance(unittest.TestCase):
    def query_files(self, directory, name='check'):
        baseline = Path(directory) / f'{name}.cypher'
        stored = Path(directory) / f'{name}.cypher'
        text = 'MATCH (p:Person {id: $id}) RETURN p.id AS value'
        baseline.write_text(text)
        stored.write_text(text)
        return baseline, stored

    def patches(self, middleware, target):
        return (
            mock.patch.object(P.C, 'new_middleware', return_value=middleware),
            mock.patch.object(P.C, 'register_indexes'),
            mock.patch.object(P.C, 'query_params', return_value={'id': 0}),
            mock.patch.object(P.W, 'samples', return_value=10),
            mock.patch.object(P, 'parameters_for',
                              side_effect=lambda _s, _w, _p, _t, sample: {'id': sample}),
        )

    def test_all_manifest_groups_are_executed(self):
        with tempfile.TemporaryDirectory() as directory:
            baseline, stored = self.query_files(directory)
            text = baseline.read_text()
            target = FakeTarget()
            patches = self.patches(FakeMiddleware(text), target)
            with patches[0], patches[1], patches[2], patches[3], patches[4]:
                entry, failures = P.validate_optimized_query(
                    target, 'neo4j', 'finbench', stored, baseline, {'check'})
        self.assertEqual(entry['manifest_samples'], 10)
        self.assertEqual(entry['checked_samples'], 10)
        self.assertEqual(len(entry['samples']), 10)
        self.assertEqual(len(target.calls), 30)
        self.assertEqual(failures, [])

    def test_wrong_generated_answer_is_not_a_text_success(self):
        with tempfile.TemporaryDirectory() as directory:
            baseline = Path(directory) / 'q18.cypher'
            stored = Path(directory) / 'q18.cypher'
            text = 'MATCH (o:Orders) WHERE o.sum > $quantity RETURN o.id AS value'
            baseline.write_text(text)
            stored.write_text(text)
            generated = text + ' /* generated */'
            target = FakeTarget(generated_rows=[])
            patches = self.patches(FakeMiddleware(generated), target)
            with patches[0], patches[1], patches[2], patches[3], patches[4]:
                entry, failures = P.validate_optimized_query(
                    target, 'neo4j', 'tpch', stored, baseline, {'q18'})
        self.assertEqual(entry['status'], 'FAILED')
        self.assertTrue(all(item['generated']['status'] == 'WRONG'
                            for item in entry['samples']))
        self.assertEqual(len(failures), 10)

    def test_execution_error_does_not_abort_remaining_groups(self):
        with tempfile.TemporaryDirectory() as directory:
            baseline = Path(directory) / 'q18.cypher'
            stored = Path(directory) / 'q18.cypher'
            text = 'MATCH (o:Orders) WHERE o.sum > $quantity RETURN o.id AS value'
            baseline.write_text(text)
            stored.write_text(text)
            target = FakeTarget(generated_error='missing private column')
            patches = self.patches(FakeMiddleware(text + ' /* generated */'), target)
            with patches[0], patches[1], patches[2], patches[3], patches[4]:
                entry, failures = P.validate_optimized_query(
                    target, 'neo4j', 'tpch', stored, baseline, {'q18'})
        self.assertEqual(entry['checked_samples'], 10)
        self.assertEqual(len(target.calls), 30)
        self.assertTrue(all(item['generated']['status'] == 'EXEC_ERROR'
                            for item in entry['samples']))
        self.assertEqual(len(failures), 10)

    def test_partial_run_is_marked_incomplete(self):
        with tempfile.TemporaryDirectory() as directory:
            baseline, stored = self.query_files(directory)
            text = baseline.read_text()
            target = FakeTarget()
            patches = self.patches(FakeMiddleware(text), target)
            with patches[0], patches[1], patches[2], patches[3], patches[4]:
                entry, failures = P.validate_optimized_query(
                    target, 'neo4j', 'finbench', stored, baseline, {'check'}, samples=1)
        self.assertEqual(entry['checked_samples'], 1)
        self.assertEqual(len(target.calls), 3)
        self.assertTrue(any('checked 1/10' in failure for failure in failures))

    def test_text_only_does_not_claim_execution(self):
        with tempfile.TemporaryDirectory() as directory:
            baseline, stored = self.query_files(directory)
            text = baseline.read_text()
            target = FakeTarget()
            patches = self.patches(FakeMiddleware(text), target)
            with patches[0], patches[1], patches[2], patches[3], patches[4]:
                entry, failures = P.validate_optimized_query(
                    target, 'neo4j', 'finbench', stored, baseline, {'check'},
                    text_only=True)
        self.assertEqual(entry['status'], 'TEXT_ONLY_OK')
        self.assertEqual(entry['checked_samples'], 0)
        self.assertEqual(target.calls, [])
        self.assertEqual(failures, [])

    def test_neo4j_finbench_keeps_window_parameters_as_integer_millis(self):
        previous = P.C.SYSTEM
        P.C.SYSTEM = 'neo4j'
        self.addCleanup(setattr, P.C, 'SYSTEM', previous)
        baseline = P.C.baseline_file('finbench', 'tcr-11')
        params = P.parameters_for('neo4j', 'finbench', baseline, baseline.read_text(), 0)
        self.assertEqual(params['start_time'], 1627020616747)
        self.assertEqual(params['end_time'], 1669690342640)
        self.assertIs(type(params['start_time']), int)



class PerGroupIndexes(unittest.TestCase):
    def test_parameter_dependent_index_scripts(self):
        self.assertTrue(P.parameter_dependent('tpch', {'q3'}))      # parameter.cypher
        self.assertTrue(P.parameter_dependent('ldbc-bi', {'bi13'}))  # '{}' template
        self.assertFalse(P.parameter_dependent('finbench', {'tcr11'}))
        self.assertFalse(P.parameter_dependent('finbench', {'missing'}))

    def test_state_columns_are_compared_by_position(self):
        a = 'WHERE o.__neug_fill_state_n_rows_6037419fc44f63fa > 0 AND o.__neug_fill_state_n_rows_aa > 0'
        b = 'WHERE o.__neug_fill_state_n_rows_909a7b8fc5d1eae1 > 0 AND o.__neug_fill_state_n_rows_bb > 0'
        self.assertEqual(P.state_columns_renamed(a), P.state_columns_renamed(b))
        swapped = 'WHERE o.__neug_fill_state_n_rows_bb > 0 AND o.__neug_fill_state_n_rows_bb > 0'
        self.assertNotEqual(P.state_columns_renamed(a), P.state_columns_renamed(swapped))

    def test_without_a_target_the_script_runs_text_only(self):
        with mock.patch.object(P, 'validate_optimized_query',
                               return_value=({'status': 'TEXT_ONLY_OK', 'checked_samples': 0,
                                              'manifest_samples': 1}, [])) as validate:
            code = P.main(['--system', 'kuzu', '--workloads', 'lsqb', '--queries', 'q1'])
        self.assertEqual(code, 0)
        self.assertTrue(validate.call_args.kwargs['text_only'])


if __name__ == '__main__':
    unittest.main()
