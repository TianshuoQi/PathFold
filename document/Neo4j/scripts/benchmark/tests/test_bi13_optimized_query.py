import json
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[4]


class Bi13OptimizedQueryTest(unittest.TestCase):
    def test_message_count_is_materialized_and_likes_match_baseline(self) -> None:
        query = (
            ROOT / "Neo4j/queries/optimized/ldbc-bi/bi-13.cypher"
        ).read_text(encoding="utf-8")

        self.assertIn("zombie.bi13MessageCount", query)
        self.assertIn("AS messageCount", query)
        self.assertIn("(country:Country {name: $country})", query)
        self.assertNotIn("zombie.countryName", query)
        self.assertEqual(2, query.count("<-[:HAS_CREATOR]-"))
        self.assertEqual(2, query.count("<-[:LIKES]-"))
        self.assertIn("WHERE likerZombie IN zombies", query)
        self.assertIn("count(likerZombie) AS zombieLikeCount", query)
        self.assertIn("count(likerPerson) AS totalLikeCount", query)

        baseline = (
            ROOT / "Neo4j/queries/baseline/ldbc-bi/bi-13.cypher"
        ).read_text(encoding="utf-8")
        marker = "WITH\n  country,\n  collect(zombie) AS zombies"
        # CICO joins clauses onto fewer lines; compare the likes part up to whitespace.
        self.assertEqual(
            " ".join(baseline[baseline.index(marker) :].split()).rstrip(";"),
            " ".join(query[query.index(marker) :].split()).rstrip(";"),
        )

    def test_parameter_setup_counts_messages_independently_of_country(self) -> None:
        setup = (
            ROOT / "Neo4j/queries/index/ldbc-bi/bi13/index.cypher"
        ).read_text(encoding="utf-8")
        parameter = (
            ROOT / "Neo4j/queries/index/ldbc-bi/bi13/parameter.cypher"
        ).read_text(encoding="utf-8")

        self.assertIn("REMOVE person.bi13MessageCount", setup)
        self.assertNotIn("SET person.countryName", setup)
        self.assertIn("MATCH (person:Person)", parameter)
        self.assertNotIn("$country", parameter)
        self.assertNotIn(":IS_PART_OF", parameter)
        self.assertNotIn(":IS_LOCATED_IN", parameter)
        self.assertNotIn("person.creationDate", parameter)
        self.assertIn(
            "OPTIONAL MATCH (person)<-[:HAS_CREATOR]-(message:Message)",
            parameter,
        )
        self.assertIn("message.creationDate < $endDate", parameter)
        self.assertIn("SET person.bi13MessageCount = messageCount", parameter)

    def test_canonical_manifest_uses_bi13_parameter_setup(self) -> None:
        manifest = json.loads((ROOT / "experiments/exp-1/manifest.json").read_text())
        query = next(q for q in manifest["queries"] if q["workload"] == "bi" and q["query"] == "BI13")
        engine = query["engines"]["neo4j"]
        self.assertEqual(engine["baseline"]["path"], "Neo4j/queries/baseline/ldbc-bi/bi-13.cypher")
        self.assertEqual(engine["optimized"]["path"], "Neo4j/queries/optimized/ldbc-bi/bi-13.cypher")
        self.assertEqual(engine["parameter_setup"]["path"], "Neo4j/queries/index/ldbc-bi/bi13/parameter.cypher")
        static_paths = [entry["path"] for entry in manifest["setup"]["neo4j"]["bi"]]
        self.assertEqual(static_paths.count("Neo4j/queries/index/ldbc-bi/bi13/index.cypher"), 1)
        self.assertNotIn(engine["parameter_setup"]["path"], static_paths)


if __name__ == "__main__":
    unittest.main()
