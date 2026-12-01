"""A scalar default must not turn missing MATCH keys into country matches."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from myscripts import frozen_manual_index_policy as policy
from myscripts.manual_index_catalog import make_catalog, TEMPLATE_ROOT
from myscripts.index_runtime_batches import runner_environment
from tests.unittest.test_manual_index_catalog import shared_workload

ROOT = Path(__file__).resolve().parents[2]
RUNNER = ROOT / "build/tests/unittest/index_rewrite_fixture_runner"


@unittest.skipUnless(RUNNER.is_file(), "Build index_rewrite_fixture_runner")
class ManualScalarPresenceExecutionTests(unittest.TestCase):
    def compare(self, country_persons):
        commands = [
            "CREATE NODE TABLE PERSON(id INT64,PRIMARY KEY(id))",
            "CREATE NODE TABLE PLACE(id INT64,name STRING,PRIMARY KEY(id))",
            "CREATE REL TABLE KNOWS(FROM PERSON TO PERSON,creationDate TIMESTAMP)",
            # The scalar lookup requires one country for each person.
            "CREATE REL TABLE ISLOCATEDIN(FROM PERSON TO PLACE, MANY_ONE)",
            "CREATE REL TABLE ISPARTOF(FROM PLACE TO PLACE, MANY_ONE)",
            "CREATE(:PERSON {id:1}),(:PERSON {id:2}),(:PERSON {id:3})",
            "MATCH(a:PERSON),(b:PERSON) WHERE (a.id=1 AND b.id=2) OR (a.id=2 AND b.id=3) OR (a.id=3 AND b.id=1) "
            "CREATE(a)-[:KNOWS {creationDate:TIMESTAMP('2011-01-05')}]->(b)",
        ]
        if country_persons:
            commands.extend([
                "CREATE(:PLACE {id:10,name:'city'}),(:PLACE {id:11,name:''})",
                "MATCH(a:PLACE),(b:PLACE) WHERE a.id=10 AND b.id=11 CREATE(a)-[:ISPARTOF]->(b)",
            ])
            for identifier in country_persons:
                commands.append(f"MATCH(p:PERSON),(c:PLACE) WHERE p.id={identifier} AND c.id=10 CREATE(p)-[:ISLOCATEDIN]->(c)")
        catalog = make_catalog()
        unit = next(c for c in catalog["candidates"] if c["name"] == "person_country")
        commands.extend(unit["schema_statements"])
        commands.append(unit["build_statement"])
        manifest = json.loads((TEMPLATE_ROOT / "enumeration/manifest-with-provenance.json").read_text())
        query = shared_workload({"bi11"})["input"]["queries"][0]
        selected = policy.original_query_policy(query, catalog, manifest)
        queries = []
        for name in ("", "missing"):
            values = {"country": name, "startDate": "2011-01-01", "endDate": "2011-01-31"}
            for arm in ("baseline", "selected", "legacy"):
                sql = selected["baseline" if arm == "baseline" else "selected"]["cypher"]
                if arm == "legacy":
                    sql = sql.replace(",countryName_present:true", "")
                sql = policy.bind_query_parameters(sql, manifest["templates"]["bi11"], values)
                queries.append({"id": name + ":" + arm, "cypher": sql})
        with tempfile.TemporaryDirectory() as temporary:
            source, output = Path(temporary) / "input.json", Path(temporary) / "output.json"
            source.write_text(json.dumps({"commands": commands, "queries": queries}))
            result = subprocess.run([str(RUNNER), str(source), str(output)], capture_output=True,
                                    text=True, timeout=45, env=runner_environment())
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            rows = {q["id"]: q for q in json.loads(output.read_text())["queries"]}
        self.assertTrue(all(q["ok"] for q in rows.values()), rows)
        for name in ("", "missing"):
            for field in ("rows", "columns", "types"):
                self.assertEqual(rows[name + ":baseline"][field], rows[name + ":selected"][field])
        self.assertEqual(rows["missing:baseline"]["rows"], [[0]])
        return rows

    def test_all_missing_country_paths_do_not_match_empty_runtime_parameter(self):
        rows = self.compare(())
        self.assertEqual(rows[":baseline"]["rows"], [[0]])
        self.assertEqual(rows[":legacy"]["rows"], [[1]])

    def test_each_of_three_country_reads_keeps_its_own_presence_guard(self):
        for missing in (1, 2, 3):
            with self.subTest(missing=missing):
                rows = self.compare(tuple(p for p in (1, 2, 3) if p != missing))
                self.assertEqual(rows[":baseline"]["rows"], [[0]])
                self.assertEqual(rows[":legacy"]["rows"], [[1]])

    def test_existing_empty_country_name_is_not_rejected(self):
        rows = self.compare((1, 2, 3))
        self.assertEqual(rows[":baseline"]["rows"], [[1]])
        self.assertEqual(rows[":legacy"]["rows"], [[1]])


if __name__ == "__main__":
    unittest.main()
