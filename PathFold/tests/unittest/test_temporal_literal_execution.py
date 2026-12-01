"""Folded temporal literals keep their types in real NeuG execution."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
RUNNER = Path(os.environ.get("NEUG_INDEX_FIXTURE_RUNNER",
                            str(ROOT / "build/tests/unittest/index_rewrite_fixture_runner")))


@unittest.skipUnless(RUNNER.is_file(), "Build index_rewrite_fixture_runner")
class TemporalLiteralExecutionTests(unittest.TestCase):
    def execute(self, queries, commands=(), expect_ok=True):
        with tempfile.TemporaryDirectory() as directory:
            source, destination = Path(directory) / "input.json", Path(directory) / "output.json"
            source.write_text(json.dumps({"commands": list(commands), "queries": [
                {"id": str(i), "cypher": query} for i, query in enumerate(queries)]}))
            run = subprocess.run([str(RUNNER), str(source), str(destination)],
                                 capture_output=True, text=True, timeout=45)
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            output = json.loads(destination.read_text())["queries"]
            for row in output:
                self.assertEqual(row["ok"], expect_ok, row)
            if not expect_ok:
                return output
            return [row["rows"] for row in output]

    def test_timestamp_and_date_literals_are_typed_after_constant_folding(self):
        rows = self.execute([
            "RETURN CAST('2012-01-01T00:00:00.123', 'TIMESTAMP'), "
            "CAST('2012-01-01', 'DATE'), "
            "'2012-01-01T00:00:00.123'",
            "RETURN date_part('year', CAST('2012-01-01', 'TIMESTAMP')), "
            "date_part('year', CAST('2012-01-01', 'DATE'))",
        ])
        self.assertEqual(rows[0][0][0], 1325376000123)
        self.assertEqual(rows[0][0][1], 1325376000000)
        self.assertEqual(rows[0][0][2], "2012-01-01T00:00:00.123")
        self.assertEqual(rows[1], [[2012, 2012]])

    def test_temporal_nulls_survive_projection(self):
        rows = self.execute([
            "RETURN CAST(NULL, 'TIMESTAMP') AS t, CAST(NULL, 'DATE') AS d",
            "WITH CAST(NULL, 'TIMESTAMP') AS t, CAST(NULL, 'DATE') AS d "
            "RETURN t, d",
        ])
        self.assertEqual(rows, [[[None, None]], [[None, None]]])

    @staticmethod
    def graph():
        commands = ["CREATE NODE TABLE Person(id INT64, birthday DATE, PRIMARY KEY(id))",
                    "CREATE REL TABLE KNOWS(FROM Person TO Person, creationDate TIMESTAMP)",
                    "CREATE (:Person {id:1, birthday:CAST('2012-01-01','DATE')})",
                    "CREATE (:Person {id:2, birthday:CAST('2011-12-31','DATE')})"]
        for date in ("2011-12-31T23:59:59.999", "2012-01-01T00:00:00",
                     "2012-06-10T12:00:00.123", "2012-12-31T23:59:59.999",
                     "2013-01-01T00:00:00"):
            commands.append("MATCH (a:Person),(b:Person) WHERE a.id=1 AND b.id=2 "
                            f"CREATE (a)-[:KNOWS {{creationDate:CAST('{date}','TIMESTAMP')}}]->(b)")
        return commands

    def test_timestamp_range_matches_year_and_respects_boundaries(self):
        prefix = "MATCH (:Person)-[e:KNOWS]->(:Person) "
        queries = [
            prefix + "WHERE CAST('2012-01-01','TIMESTAMP') <= e.creationDate "
            "AND e.creationDate < CAST('2013-01-01','TIMESTAMP') RETURN count(e)",
            prefix + "WHERE date_part('year', e.creationDate)=2012 RETURN count(e)",
            prefix + "WHERE e.creationDate=CAST('2012-06-10T12:00:00.123','TIMESTAMP') RETURN count(e)",
            prefix + "WHERE CAST('2013-01-01','TIMESTAMP') <= e.creationDate "
            "AND e.creationDate < CAST('2014-01-01','TIMESTAMP') RETURN count(e)",
            "MATCH (p:Person) WHERE p.birthday=CAST('2012-01-01','DATE') RETURN p.id",
        ]
        # Repeating the same range in one connection also exercises plan reuse.
        rows = self.execute(queries + [queries[0]], self.graph())
        self.assertEqual(rows, [[[3]], [[3]], [[1]], [[1]], [[1]], [[3]]])

    def test_temporal_constants_and_typed_nulls_work_in_case(self):
        rows = self.execute([
            "MATCH (p:Person) RETURN p.id, "
            "CASE WHEN p.id=1 THEN CAST('2012-01-01','TIMESTAMP') "
            "ELSE CAST('2013-01-01','TIMESTAMP') END AS t ORDER BY p.id",
            "MATCH (p:Person) RETURN p.id, "
            "CASE WHEN p.id=1 THEN CAST(NULL,'TIMESTAMP') "
            "ELSE CAST('2013-01-01','TIMESTAMP') END AS t ORDER BY p.id",
            "MATCH (p:Person) RETURN p.id, "
            "CASE WHEN p.id=1 THEN CAST(NULL,'DATE') "
            "ELSE CAST('2013-01-01','DATE') END AS d ORDER BY p.id",
        ], self.graph())
        self.assertEqual(rows[0], [[1, 1325376000000], [2, 1356998400000]])
        self.assertEqual(rows[1], [[1, None], [2, 1356998400000]])
        self.assertEqual(rows[2], [[1, None], [2, 1356998400000]])

    def test_temporal_schema_defaults_preserve_scalar_wire_representation(self):
        rows = self.execute([
            "MATCH (p:Person) RETURN p.birthday, p.created",
        ], [
            "CREATE NODE TABLE Person(id INT64, "
            "birthday DATE DEFAULT DATE('2012-01-01'), "
            "created TIMESTAMP DEFAULT TIMESTAMP('2012-01-01 00:00:00.123'), PRIMARY KEY(id))",
            "CREATE (:Person {id:1})",
        ])
        self.assertEqual(rows, [[[1325376000000, 1325376000123]]])

    def test_interval_cast_preserves_units_sign_and_fraction(self):
        rows = self.execute([
            "RETURN CAST('1 DAY','INTERVAL'), CAST('100 DAYS','INTERVAL'), "
            "CAST('-1 DAY','INTERVAL'), CAST('+2 DAYS','INTERVAL'), "
            "CAST('-1.5 DAYS','INTERVAL'), CAST('1 DAY 2 DAYS','INTERVAL')",
            "RETURN CAST(NULL,'INTERVAL')",
            "MATCH (p:Person) RETURN p.id, p.birthday + CAST('1 DAY','INTERVAL') AS d ORDER BY p.id",
            "MATCH (p:Person) RETURN p.id, "
            "CAST('2012-01-01','TIMESTAMP') + CAST('100 DAYS','INTERVAL') AS t ORDER BY p.id",
            "MATCH (:Person)-[e:KNOWS]->(:Person) WHERE e.creationDate="
            "CAST('2012-06-10T12:00:00.123','TIMESTAMP') "
            "RETURN e.creationDate + CAST('1 DAY','INTERVAL'), "
            "e.creationDate + CAST('-1 DAY','INTERVAL'), "
            "e.creationDate + CAST('-1.5 DAYS','INTERVAL')",
        ], self.graph())
        self.assertEqual(rows[0], [["1 day", "100 days", "-1 days", "2 days",
                                   "-1 days -12 hours", "3 days"]])
        self.assertEqual(rows[1], [[None]])
        self.assertEqual(rows[2], [[1, 1325462400000], [2, 1325376000000]])
        self.assertEqual(rows[3], [[1, 1334016000000], [2, 1334016000000]])
        self.assertEqual(rows[4], [[1339416000123, 1339243200123, 1339200000123]])

    def test_interval_overflow_is_rejected(self):
        self.execute([
            f"RETURN CAST('{value}', 'INTERVAL')" for value in (
                "2147483648 DAYS", "-2147483649 DAYS", "178956971 YEARS",
                "2147483647 DAYS 1 DAY", "9223372036854775807 SECONDS",
                "9223372036854775807 MICROSECONDS 1 MICROSECOND",
                "-9223372036854775808 MICROSECONDS -1 MICROSECOND",
                "not-a-number 1 DAY",
            )
        ], expect_ok=False)

    def test_interval_subtraction_rejects_unrepresentable_negation(self):
        commands = [
            "CREATE NODE TABLE Person(id INT64, t TIMESTAMP, d DATE, PRIMARY KEY(id))",
            "CREATE (:Person {id:1, t:CAST('2012-01-01','TIMESTAMP'), d:CAST('2012-01-01','DATE')})",
        ]
        # Read a stored property so subtraction is executed by the runtime,
        # rather than being folded entirely by the compiler.
        errors = self.execute([
            f"MATCH (p:Person) RETURN p.{field} - CAST('{value}', 'INTERVAL')"
            for field in ("t", "d")
            for value in ("-9223372036854775808 MICROSECONDS",
                          "-2147483648 DAYS", "-2147483648 MONTHS")
        ], commands, expect_ok=False)
        for error in errors:
            self.assertIn("Interval field is out of range when negated", error["error"])
        rows = self.execute([
            "MATCH (p:Person) RETURN p.t - CAST('-1 DAY','INTERVAL'), "
            "p.d - CAST('-1 DAY','INTERVAL')",
        ], commands)
        self.assertEqual(rows, [[[1325462400000, 1325462400000]]])


if __name__ == "__main__":
    unittest.main()
