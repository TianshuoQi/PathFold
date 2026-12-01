"""Native parameter regressions; run with the built NeuG binding on PYTHONPATH."""
import datetime as dt
import gc
import os
import tempfile
import unittest
from neug.database import Database


class RewriteParameters(unittest.TestCase):
    def setUp(self):
        self.db_directory = tempfile.TemporaryDirectory(prefix="rewrite-db-")
        self.db = Database(db_path=self.db_directory.name, mode="w", max_thread_num=1, checkpoint_on_close=False)
        self.c = self.db.connect()
        self.query("CREATE NODE TABLE N(id INT64, name STRING, PRIMARY KEY(id))")
        self.query("CREATE REL TABLE E(FROM N TO N, timestamp TIMESTAMP)")
        self.query("CREATE (:N {id:1}), (:N {id:2})")
        self.query("MATCH (a:N {id:1}), (b:N {id:2}) CREATE (a)-[:E {timestamp:TIMESTAMP('2022-01-01 00:00:00.123')}]->(b)")

    def tearDown(self):
        self.c.close()
        self.db._connections.clear()
        self.c = None
        gc.collect()
        self.db.close()
        self.db_directory.cleanup()

    def query(self, text, **params):
        return list(self.c.execute(text, parameters=params))

    def install_window_index(self):
        self.query("ALTER TABLE N ADD incoming INT64 DEFAULT 0")
        self.query("FILL N(incoming) FROM (MATCH (n:N)<-[e:E]-(:N) WHERE TIMESTAMP('2021-07-23 06:10:16.747') < e.timestamp AND e.timestamp < TIMESTAMP('2022-11-29 02:52:22.640') RETURN n.id,count(e))")

    def test_bound_rewrite_is_isolated_by_parameter_values(self):
        self.install_window_index()
        query = "// $not_a_parameter\nMATCH (n:N {id:$id})<-[e:E]-(:N) WHERE $start_time < e.timestamp AND e.timestamp < $end_time RETURN count(e)"
        parameters = dict(id=2, start_time=dt.datetime(2021,7,23,6,10,16,747000), end_time=dt.datetime(2022,11,29,2,52,22,640000))
        with tempfile.TemporaryFile() as log:
            saved = os.dup(2)
            try:
                os.dup2(log.fileno(),2)
                self.assertEqual(self.query(query, **parameters), [[1]])
            finally:
                os.dup2(saved,2)
                os.close(saved)
            log.seek(0)
            self.assertIn("Successfully applied", log.read().decode(errors="replace"))
        self.assertEqual(self.query(query, id=2, start_time=dt.datetime(2023,1,1), end_time=dt.datetime(2024,1,1)), [[0]])
        self.assertEqual(self.query(query, **parameters), [[1]])
        self.assertEqual(self.query(query, **dict(parameters,id=999)), [[0]])

    def test_specialization_preserves_escaping_precision_and_column_names(self):
        self.install_window_index()
        label = "O'Reilly \"quoted\" \\ $id\n第二行"
        self.query("MATCH (n:N {id:2}) SET n.name=" + '"' + label.replace('\\', '\\\\').replace('"', '\\"') + '"' )
        query = "MATCH (n:N {id:$id}) WHERE n.name=$label RETURN $label, '$label' AS quoted, 1.2345678901234567*$scale AS precise"
        for scale in [1.0000000001,1.0000000002,1.0000000001]:
            parameters = dict(id=2,label=label,scale=scale)
            previous = os.environ.get("NEUG_DISABLE_INDEX_REWRITE")
            try:
                os.environ["NEUG_DISABLE_INDEX_REWRITE"] = "1"
                baseline = self.c.execute(query, parameters=parameters)
                expected_names, expected = baseline.column_names(), list(baseline)
                self.assertEqual(len(expected), 1)
                self.assertEqual(expected[0][0], label)
                os.environ["NEUG_DISABLE_INDEX_REWRITE"] = "0"
                optimized = self.c.execute(query, parameters=parameters)
                self.assertEqual(optimized.column_names(), expected_names)
                self.assertEqual(list(optimized), expected)
            finally:
                if previous is None:
                    os.environ.pop("NEUG_DISABLE_INDEX_REWRITE",None)
                else:
                    os.environ["NEUG_DISABLE_INDEX_REWRITE"] = previous

    def test_repeated_substitution_observes_index_replacement(self):
        self.install_window_index()
        query = "MATCH(n:N {id:$id})<-[e:E]-(:N) WHERE $start_time < e.timestamp AND e.timestamp < $end_time RETURN count(e)"
        parameters = dict(id=2, start_time=dt.datetime(2021,7,23,6,10,16,747000), end_time=dt.datetime(2022,11,29,2,52,22,640000))
        for _ in range(3):
            self.assertEqual(self.query(query, **parameters), [[1]])
        for table,name,kind,props in self.query('CALL SHOW_INDEXES() RETURN *'):
            if 'incoming' in props:
                self.query("CALL DROP_INDEX('" + table + "','" + name + "') RETURN *")
        self.query("MATCH(n:N) SET n.incoming=0")
        self.query("FILL N(incoming) FROM (MATCH(n:N)<-[e:E]-(:N) WHERE TIMESTAMP('2023-01-01') < e.timestamp AND e.timestamp < TIMESTAMP('2024-01-01') RETURN n.id,count(e))")
        for _ in range(3):
            self.assertEqual(self.query(query, **parameters), [[1]])
        self.assertEqual(self.query(query, **dict(parameters,start_time=dt.datetime(2023,1,1),end_time=dt.datetime(2024,1,1))), [[0]])

    def test_iso_datetime_and_epoch_milliseconds(self):
        query = "MATCH ()-[e:E]->() WHERE $start_time < e.timestamp AND e.timestamp < $end_time RETURN count(*)"
        for start,end in [
            (dt.datetime(2021,7,23,6,10,16,747000), dt.datetime(2022,11,29,2,52,22,640000)),
            ("2021-07-23T06:10:16.747", "2022-11-29T02:52:22.640"),
            ("2021-07-23 06:10:16.747", "2022-11-29 02:52:22.640"),
            (1627020616747,1669690342640),
            ("1627020616747","1669690342640"),
        ]:
            with self.subTest(start=start):
                self.assertEqual(self.query(query,start_time=start,end_time=end),[[1]])
        self.assertEqual(self.query(query,start_time=dt.datetime(2023,1,1),end_time=dt.datetime(2024,1,1)),[[0]])
        # Reusing the text with different values must never reuse a stale answer.
        self.assertEqual(self.query(query,start_time=1627020616747,end_time=1669690342640),[[1]])

    def test_timestamp_comparison_keeps_milliseconds(self):
        query = "MATCH ()-[e:E]->() WHERE e.timestamp = $time RETURN count(*)"
        self.assertEqual(self.query(query,time=dt.datetime(2022,1,1,0,0,0,123000)),[[1]])
        self.assertEqual(self.query(query,time=dt.datetime(2022,1,1,0,0,0,124000)),[[0]])

    def test_datetime_round_trip_is_not_a_year_prefix(self):
        query = "MATCH ()-[e:E]->() WHERE e.timestamp > $time RETURN count(*)"
        self.assertEqual(self.query(query,time=dt.datetime(2023,1,1)),[[0]])


if __name__ == "__main__":
    unittest.main()
