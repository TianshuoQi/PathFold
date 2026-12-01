"""Dependency-free protocol checks; no database or experiment artifacts."""
import datetime
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'myscripts'))
from run_neug_exp1_baseline import DEFAULT_QUERIES, NeuGEngine, select_queries, dataset_directory


class TextSource:
    def __init__(self, text):
        self.text = text

    def read_text(self):
        return self.text


class MeasurementAdapter(unittest.TestCase):
    def test_validation_and_formal_outputs_are_separate(self):
        root = Path('/data/work')
        self.assertEqual(dataset_directory(root, 'bi-sf1'), root / 'validation/bi-sf1/neug')
        self.assertEqual(dataset_directory(root, 'bi-sf10'), root / 'experiments/exp1/part1/neug/bi-sf10')

    def test_default_scope_and_explicit_control(self):
        part = SimpleNamespace(QUERIES=tuple(range(1, 21)), EXCLUDED={})
        part.selected = lambda system: [q for q in part.QUERIES if q not in part.EXCLUDED[system]]
        self.assertEqual(select_queries(part, ''), list(DEFAULT_QUERIES))
        self.assertEqual(len(DEFAULT_QUERIES), 16)
        self.assertEqual(select_queries(part, '11,15,17'), [11, 15, 17])
        for excluded in ('1', '7', '18'):
            with self.assertRaises(ValueError):
                select_queries(part, excluded)

    def engine(self, query, number):
        engine = NeuGEngine.__new__(NeuGEngine)
        engine.templates = {number: TextSource(query)}
        engine.part = SimpleNamespace(strip=str.strip, common=SimpleNamespace(canonical=lambda rows: rows))
        engine.split_statements = lambda text: [s for s in text.split(';') if s.strip()]
        engine.f = SimpleNamespace(sql_literal=str)
        engine.calls = []

        def execute(statement, parameters):
            engine.calls.append((statement.strip(), parameters))
            return [[len(engine.calls)]]

        engine.conn = SimpleNamespace(execute=execute)
        return engine

    def test_bi15_times_every_original_statement_in_order(self):
        query = 'ALTER TABLE KNOWS ADD IF NOT EXISTS w DOUBLE;MATCH ()-[k:KNOWS]->() SET k.w=1;MATCH (n) WITH n,sum($value) AS total SET n.w=total;MATCH p=()-->() RETURN p'
        engine = self.engine(query, 15)
        with patch('run_neug_exp1_baseline.time.perf_counter', side_effect=[10.0, 14.0]) as timer:
            elapsed, rows = engine.execute(query, dict(value=2))
        self.assertEqual(elapsed, 4.0)
        self.assertEqual(timer.call_count, 2)
        self.assertEqual(len(engine.calls), 4)
        self.assertIn('sum(2)', engine.calls[2][0])
        self.assertEqual(rows, [[4]])

    def test_bi12_keeps_native_parameter_types_and_ignores_unused_bindings(self):
        query = 'MATCH(n) WHERE n.created>$start RETURN n'
        engine = self.engine(query, 12)
        start = datetime.datetime(2020, 1, 1)
        engine.execute(query, dict(start=start, unused='not a binding'))
        self.assertEqual(engine.calls, [(query, dict(start=start))])

    def test_authoritative_sf1_bi17_empty_case_is_rejected(self):
        query = 'MATCH(n) RETURN n'
        engine = self.engine(query, 17)
        engine.templates[17].parent = SimpleNamespace(name='bi17')
        engine.templates[17].name = 'query.cypher'
        engine.h = SimpleNamespace(fill_bi_template=lambda rel, text, params: text)
        engine.conn = SimpleNamespace(execute=lambda statement, parameters: [])
        engine.dataset = 'bi-sf1'
        with self.assertRaisesRegex(RuntimeError, 'SF1 BI17 validation'):
            engine.execute(query, {})
        engine.dataset = 'bi-sf10'
        self.assertEqual(engine.execute(query, {})[1], [])


if __name__ == '__main__':
    unittest.main()
