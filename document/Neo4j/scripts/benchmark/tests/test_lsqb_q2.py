from __future__ import annotations

import unittest
from pathlib import Path


REPO = Path(__file__).resolve().parents[4]
QUERIES = REPO / "Neo4j" / "queries"


class Neo4jLsqbQ2Tests(unittest.TestCase):
    def test_q2_materializes_directional_knows_counts(self) -> None:
        index = (
            QUERIES / "index" / "lsqb" / "q2" / "index.cypher"
        ).read_text(encoding="utf-8")
        optimized = (
            QUERIES / "optimized" / "lsqb" / "q2.cypher"
        ).read_text(encoding="utf-8")

        for field in ("q2_cnt_fwd", "q2_cnt_rev"):
            self.assertIn(f"SET knows.{field}", index)
            self.assertIn(f".{field}", optimized)
        self.assertNotIn("SET knows.q2_count", index)
        self.assertNotIn(".q2_count)", optimized)

    def test_q2_binds_knows_before_each_aggregation(self) -> None:
        index = (
            QUERIES / "index" / "lsqb" / "q2" / "index.cypher"
        ).read_text(encoding="utf-8")

        self.assertIn(
            "(replyAuthor:Person)-[knows:KNOWS]->(postAuthor:Person)", index
        )
        self.assertIn("(person1:Person)-[knows:KNOWS]->(person2:Person)", index)
        self.assertEqual(2, index.count("WITH knows, count(comment) AS replyCount"))


if __name__ == "__main__":
    unittest.main()
