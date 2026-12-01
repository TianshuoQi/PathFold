"""A retained COUNT-carrier edge must execute in a three-way intersection."""
from collections import Counter
from itertools import product
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from myscripts.index_runtime_batches import runner_environment


RUNNER = Path(os.environ.get(
    "NEUG_INDEX_FIXTURE_RUNNER",
    Path(__file__).resolve().parents[2] / "build/tests/unittest/index_rewrite_fixture_runner",
))
ORIGINAL = """MATCH (person2:Person)-[:Person_isLocatedIn_City]->(city2:City)
                        -[:City_isPartOf_Country]->(country),
  (country:Country)<-[:City_isPartOf_Country]-(city1:City)
     <-[:Person_isLocatedIn_City]-(person1:Person)-[:Person_knows_Person]-(person2)
     -[:Person_knows_Person]-(person3:Person)-[:Person_isLocatedIn_City]->(city3:City)
     -[:City_isPartOf_Country]->(country),
  (person3)-[:Person_knows_Person]-(person1)
"""
REWRITTEN = """MATCH
  (person3:Person)-[:Person_knows_Person]-(person1:Person),
  (person1)-[:Person_knows_Person]-(person2:Person),
  (person2)-[:Person_knows_Person]-(person3),
  (person3)-[:Person_isLocatedIn_City]->(city3:City),
  (city3)-[:City_isPartOf_Country]->(country:Country),
  (person2)-[:Person_isLocatedIn_City]->(city2:City),
  (city2)-[:City_isPartOf_Country]->(country),
  (person1)-[carrier:PersonCountryCounts]->(country)
"""
RESTORE_COUNT = """RETURN CASE WHEN SUM(carrier.multiplicity) IS NULL THEN 0
                             ELSE SUM(carrier.multiplicity) END AS count"""


def fixture(mode):
    commands = [
        "CREATE NODE TABLE Person(PersonId INT64 PRIMARY KEY)",
        "CREATE NODE TABLE City(CityId INT64 PRIMARY KEY)",
        "CREATE NODE TABLE Country(CountryId INT64 PRIMARY KEY)",
        "CREATE REL TABLE Person_knows_Person(FROM Person TO Person)",
        "CREATE REL TABLE Person_isLocatedIn_City(FROM Person TO City)",
        "CREATE REL TABLE City_isPartOf_Country(FROM City TO Country)",
    ]
    relationships = {
        "Person_knows_Person": ("Person", "PersonId", "Person", "PersonId",
                                [(1, 2), (1, 2), (2, 3), (3, 1)]),
        "Person_isLocatedIn_City": ("Person", "PersonId", "City", "CityId",
                                    [(1, 11), (1, 11), (2, 11), (3, 11)]),
        "City_isPartOf_Country": ("City", "CityId", "Country", "CountryId",
                                  [(11, 21), (11, 21)]),
    }
    if mode != "empty_vertices":
        commands.extend([
            "CREATE (:Person {PersonId:1}), (:Person {PersonId:2}), (:Person {PersonId:3})",
            "CREATE (:City {CityId:11}), (:Country {CountryId:21})",
        ])
    if mode == "populated":
        for label, (source, source_key, target, target_key, pairs) in relationships.items():
            commands.extend(
                f"MATCH (a:{source} {{{source_key}:{a}}}), "
                f"(b:{target} {{{target_key}:{b}}}) CREATE (a)-[:{label}]->(b)"
                for a, b in pairs
            )
    commands.extend([
        "CREATE REL TABLE PersonCountryCounts(FROM Person TO Country, multiplicity INT64)",
        """FILL PersonCountryCounts() FROM (
          MATCH (n0:City)-[e0:City_isPartOf_Country]->(n2:Country),
                (n1:Person)-[e1:Person_isLocatedIn_City]->(n0:City)
          RETURN n1.PersonId, n2.CountryId, COUNT(*)
        )""",
    ])
    knows = Counter()
    for a, b in relationships["Person_knows_Person"][-1]:
        knows[a, b] += 1
        knows[b, a] += 1
    located = Counter(relationships["Person_isLocatedIn_City"][-1])
    part = Counter(relationships["City_isPartOf_Country"][-1])
    predicates = {
        "all": ("", lambda a, b, c: True),
        "pinned": ("WHERE person1.PersonId = 1 ", lambda a, b, c: a == 1),
        "ordered": ("WHERE person1.PersonId < person2.PersonId "
                    "AND person2.PersonId < person3.PersonId ", lambda a, b, c: a < b < c),
    }
    expected, queries = {}, []
    for key, (predicate, accepts) in predicates.items():
        expected[key] = 0 if mode != "populated" else sum(
            knows[a, b] * knows[b, c] * knows[c, a]
            * located[a, 11] * located[b, 11] * located[c, 11] * part[11, 21] ** 3
            for a, b, c in product((1, 2, 3), repeat=3) if accepts(a, b, c)
        )
        queries.extend([
            {"id": f"original:{key}", "cypher": ORIGINAL + predicate + "RETURN count(*) AS count"},
            {"id": f"rewritten:{key}", "cypher": REWRITTEN + predicate + RESTORE_COUNT},
        ])
    return {"commands": commands, "queries": queries}, expected


@unittest.skipUnless(RUNNER.is_file(), "build index_rewrite_fixture_runner first")
class MultiIntersectCountExecution(unittest.TestCase):
    def check_mode(self, mode):
        request, expected = fixture(mode)
        if mode == "populated":
            self.assertEqual(expected, {"all": 192, "pinned": 64, "ordered": 32})
        with tempfile.TemporaryDirectory() as temporary:
            evidence = os.environ.get("NEUG_MULTI_INTERSECT_EVIDENCE")
            root = Path(evidence) / mode if evidence else Path(temporary)
            root.mkdir(parents=True, exist_ok=True)
            (root / "input.json").write_text(json.dumps(request, indent=2) + "\n")
            proc = subprocess.run(
                [str(RUNNER), str(root / "input.json"), str(root / "output.json")],
                env=runner_environment(implicit_rewrite=False), text=True,
                capture_output=True, timeout=120,
            )
            (root / "runner.log").write_text(proc.stdout + proc.stderr)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            result = json.loads((root / "output.json").read_text())
            self.assertEqual(len(result["queries"]), 6)
            for row in result["queries"]:
                with self.subTest(query=row["id"]):
                    self.assertTrue(row["ok"], row)
                    self.assertEqual(row["rows"], [[expected[row["id"].split(":")[1]]]])

    def test_empty_vertices(self):
        self.check_mode("empty_vertices")

    def test_empty_edges(self):
        self.check_mode("empty_edges")

    def test_parallel_edges_and_count_carrier(self):
        self.check_mode("populated")


if __name__ == "__main__":
    unittest.main()
