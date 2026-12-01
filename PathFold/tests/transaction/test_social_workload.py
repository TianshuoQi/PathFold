#!/usr/bin/env python3
"""Small adversarial parser/grouping tests; integration inputs use the real SF10 data."""
import gzip
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import social_workload as workload


TIME = "2012-11-29T03:00:00.000+00:00"


def vertex(label, identifier, action="insert"):
    return {
        "op": action + "_vertex",
        "label": label,
        "id": identifier,
        "properties": {},
        "source": {"file": "unit.csv", "line": 2},
    }


def edge(src_label, src, relation, dst_label, dst, action="insert"):
    return {
        "op": action + "_edge",
        "src_label": src_label,
        "src": src,
        "label": relation,
        "dst_label": dst_label,
        "dst": dst,
        "properties": {},
        "source": {"file": "unit.csv", "line": 2},
    }


def comment(identifier, parent_label="POST", parent=100):
    return [
        vertex("COMMENT", identifier),
        edge("COMMENT", identifier, "HASCREATOR", "PERSON", 9),
        edge("COMMENT", identifier, "ISLOCATEDIN", "PLACE", 8),
        edge("COMMENT", identifier, "REPLYOF", parent_label, parent),
    ]


class SocialWorkloadTest(unittest.TestCase):
    def test_header_mapping_preserves_large_id_and_education_fields(self):
        op = workload.operation(
            "Person_studyAt_University",
            ["creationDate", "PersonId", "UniversityId", "classYear"],
            [TIME, "37383395371123", "4997", "2009"],
            "insert",
            {},
        )
        self.assertEqual(op["src"], 37383395371123)
        self.assertEqual(op["dst_label"], "ORGANISATION")
        self.assertEqual(op["properties"], {"creationDate": TIME, "classYear": "2009"})

    def test_same_time_comments_are_separate_transactions(self):
        rows = comment(1) + comment(2)
        groups = list(workload.group_timestamp(TIME, rows))
        self.assertEqual([t["kind"] for t in groups], ["create_comment"] * 2)
        self.assertEqual([len(t["operations"]) for t in groups], [4, 4])

    def test_same_time_reply_dependency_precedes_smaller_child_id(self):
        groups = list(
            workload.group_timestamp(TIME, comment(1, "COMMENT", 2) + comment(2))
        )
        self.assertEqual([t["operations"][0]["id"] for t in groups], [2, 1])

    def test_cyclic_replies_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "Cyclic"):
            list(
                workload.group_timestamp(
                    TIME, comment(1, "COMMENT", 2) + comment(2, "COMMENT", 1)
                )
            )

    def test_missing_parent_is_not_silently_dropped(self):
        with self.assertRaisesRegex(ValueError, "REPLYOF"):
            list(workload.group_timestamp(TIME, comment(1)[:-1]))

    def test_orphan_structural_edge_rejected(self):
        with self.assertRaisesRegex(ValueError, "Missing creation"):
            list(
                workload.group_timestamp(
                    TIME, [edge("COMMENT", 1, "HASCREATOR", "PERSON", 9)]
                )
            )

    def test_new_post_owns_incoming_container_edge(self):
        rows = [
            vertex("POST", 5),
            edge("POST", 5, "HASCREATOR", "PERSON", 9),
            edge("POST", 5, "ISLOCATEDIN", "PLACE", 8),
            edge("FORUM", 6, "CONTAINEROF", "POST", 5),
        ]
        groups = list(workload.group_timestamp(TIME, rows))
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["kind"], "create_post")
        self.assertEqual(len(groups[0]["operations"]), 4)

    def test_delete_subthread_is_atomic_but_shared_author_does_not_merge(self):
        rows = [vertex("COMMENT", i, "delete") for i in (1, 2, 3)]
        rows += [
            edge("COMMENT", i, "HASCREATOR", "PERSON", 9, "delete") for i in (1, 2, 3)
        ]
        rows += [
            edge("COMMENT", 2, "REPLYOF", "COMMENT", 1, "delete"),
            edge("PERSON", 7, "LIKES", "COMMENT", 2, "delete"),
        ]
        groups = list(workload.group_timestamp(TIME, rows))
        self.assertEqual(len(groups), 2)
        sets = [
            {op["id"] for op in group["operations"] if op["op"] == "delete_vertex"}
            for group in groups
        ]
        self.assertIn({1, 2}, sets)
        self.assertIn({3}, sets)
        self.assertEqual(sum(len(group["operations"]) for group in groups), len(rows))
        for group in groups:
            actions = [op["op"] for op in group["operations"]]
            first_vertex = actions.index("delete_vertex")
            self.assertTrue(all(a == "delete_vertex" for a in actions[first_vertex:]))

    def test_unlike_and_unfriend_are_independent(self):
        rows = [
            edge("PERSON", 1, "LIKES", "POST", 9, "delete"),
            edge("PERSON", 1, "KNOWS", "PERSON", 2, "delete"),
        ]
        groups = list(workload.group_timestamp(TIME, rows))
        self.assertEqual(
            {t["kind"] for t in groups}, {"remove_like_post", "remove_friendship"}
        )

    def test_gzip_csv_quotes_and_empty_shard(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "rows.csv.gz"
            with gzip.open(path, "wt") as stream:
                stream.write('id|content\n1|"a|b"\n')
            self.assertEqual(list(workload.csv_rows(path))[0][1], ["1", "a|b"])
            with gzip.open(path, "wt") as stream:
                stream.write("id|content\n")
            self.assertEqual(list(workload.csv_rows(path)), [])

    def test_unsorted_stream_fails_instead_of_reordering_dependencies(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "batch_id=2012-11-29"
            folder.mkdir()
            path = folder / "part.csv.gz"
            with gzip.open(path, "wt") as stream:
                stream.write(
                    "creationDate|Person1Id|Person2Id\n"
                    "2012-11-29T04:00:00.000+00:00|1|2\n"
                    "2012-11-29T03:00:00.000+00:00|3|4\n"
                )
            inventory = {str(path.relative_to(root)): {}}
            with self.assertRaisesRegex(ValueError, "Unsorted"):
                list(
                    workload.file_events(
                        root, path, "inserts", "Person_knows_Person", inventory
                    )
                )

    def test_fixture_includes_unlisted_edges_incident_to_deleted_vertex(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output = root / "output"
            output.mkdir()
            person = root / "Person.csv"
            person.write_text("id|firstName\n1|A\n2|B\n3|C\n")
            friends = root / "Person_knows_Person.csv"
            friends.write_text(
                "Person1Id|Person2Id|creationDate\n1|2|" + TIME + "\n2|3|" + TIME + "\n"
            )
            (output / "transactions.jsonl").write_text(
                json.dumps({"operations": [vertex("PERSON", 1, "delete")]}) + "\n"
            )
            tables = [("Person", [person]), ("Person_knows_Person", [friends])]
            with patch.object(
                workload, "snapshot_tables", side_effect=lambda _: iter(tables)
            ):
                result = workload.write_fixture(root, output)
            self.assertEqual(result["vertices"], 2)
            edges = [
                json.loads(line)
                for line in (output / "fixture-edges.jsonl").read_text().splitlines()
            ]
            self.assertEqual([(e["src"], e["dst"]) for e in edges], [(1, 2)])


if __name__ == "__main__":
    unittest.main()
