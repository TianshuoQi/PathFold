import json
import copy
import contextlib
import io
from pathlib import Path
import sys
import tempfile
import unittest

from selection.engine_root import engine_available
from unittest.mock import patch

from selection import generate as hetionet


@unittest.skipUnless(engine_available(), 'needs the PathFold engine source (PATHFOLD_SOURCE)')
class HetionetSelectionInput(unittest.TestCase):
    def test_preserves_upstream_text_and_counts_without_inventing_arrivals(self):
        source = hetionet.ARCHIVE / "NeuG/inputs/hetionet-history/history.json"
        original = json.loads(source.read_text())["history"]
        job = hetionet.prepare_job(source)
        self.assertEqual({row["cypher"] for row in original},
                         {row["cypher"] for row in job["queries"]})
        self.assertEqual(len(job["queries"]), 26)
        self.assertEqual(sum(e["count"] for q in job["queries"] for e in q["executions"]), 78)
        self.assertTrue(job["history_metadata"]["arrival_summary"]["normalization_only"])
        self.assertNotIn("first_arrival", job["history_metadata"]["arrival_summary"])
        self.assertFalse(job["limits"]["complete"])

    def test_scope_filter_keeps_entire_witness_and_counts_query_once(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "history.json"
            source.write_text(json.dumps([{
                "query_id": "q", "count": 7,
                "cypher": "MATCH (c:Compound)-[:BINDS_CbG]-(g:Gene) "
                          "MATCH (g)-[:ASSOCIATES_DaG]-(d:Disease) RETURN count(*) AS count"}]))
            job = hetionet.prepare_job(source)
        qid = job["queries"][0]["id"]
        result = {"input": job, "coverage": [],
                  "candidates": [{"definition_key": key} for key in ("a", "b", "whole")],
                  "uses": [
                      {"source": qid + "/0/0", "definitions": ["a", "b"],
                       "remaining_relationships": [], "reads": [
                           {"covered_relationships": [0]}, {"covered_relationships": [1]}]},
                      {"source": qid + "/0/0", "definitions": ["whole"],
                       "remaining_relationships": [], "reads": [{"covered_relationships": [0, 1]}]}]}
        result = hetionet.restrict_scope(result)
        self.assertEqual(len(result["uses"]), 1)
        self.assertEqual(result["uses"][0]["definitions"], ["a", "b"])
        self.assertEqual(len(result["uses"][0]["reads"]), 2)
        self.assertEqual(result["workload_summary"]["executions_with_candidate"], 7)
        self.assertEqual([row["execution_count"] for row in result["candidate_workload"]], [7, 7])

    def test_measurement_budget_covers_deep_and_shallow_complete_plans(self):
        enumeration = {"candidates": [], "uses": []}
        plans = []
        for index, depth in enumerate([1, 1, 1, 2, 3]):
            cid = str(index)
            enumeration["candidates"].append({"id": cid, "keys": ["key"]})
            enumeration["uses"].append({"reads": [{"covered_relationships": list(range(depth))}]})
            plans.append({"id": cid, "query_id": "q", "explicit_views": [cid],
                          "requires": [cid], "evidence": {"use_indices": [index]}})
        result = hetionet.stratify_plans({"pending_plans": plans}, enumeration, 3)
        self.assertEqual([p["id"] for p in result["pending_plans"]], ["4", "3", "0"])
        self.assertEqual(result["pending_plans"][0], plans[4])
        self.assertFalse(result["measurement_schedule"]["uses_cost_or_reference_labels"])
        self.assertTrue(result["queries"]["q"]["truncated"])
        self.assertIn("measurement_schedule_limit", result["queries"]["q"]["truncation_reasons"])

    def test_raw_readiness_precedes_scope_filter_and_records_both_denominators(self):
        job = dict(schema='unused-schema.yaml', limits={}, history_metadata={}, queries=[
            dict(id='q', templates=['q'], executions=[dict(count=1)], role='workload')])
        raw = dict(coverage=[], candidates=[dict(definition_key=name) for name in ('proper', 'whole')],
            uses=[dict(source='q/0/0', definitions=['proper'], remaining_relationships=[1],
                       reads=[dict(covered_relationships=[0])]),
                  dict(source='q/0/0', definitions=['whole'], remaining_relationships=[],
                       reads=[dict(covered_relationships=[0, 1])])])
        scoped = hetionet.restrict_scope(dict(copy.deepcopy(raw), input=copy.deepcopy(job)))
        self.assertEqual([c['definition_key'] for c in scoped['candidates']], ['proper'])
        for excluded_candidate_succeeds in (False, True):
            with self.subTest(excluded_candidate_succeeds=excluded_candidate_succeeds), \
                    tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                history, engine, output = root / 'history.json', root / 'engine', root / 'output'
                history.write_text('{}')
                engine.write_text('mock enumerator')

                def enumerate_raw(command, **kwargs):
                    Path(command[2]).write_text(json.dumps(raw))

                def certify(path, schema, folder, **kwargs):
                    self.assertEqual(path, output / 'raw-enumeration.json')
                    enumeration = json.loads(path.read_text())
                    self.assertEqual([c['definition_key'] for c in enumeration['candidates']],
                                     ['proper', 'whole'])
                    self.assertEqual(len(enumeration['candidate_workload']), 2)
                    self.assertTrue(all(use['candidate_ids'] for use in enumeration['uses']))
                    ids = [c['id'] for c in enumeration['candidates']]
                    read = dict(table='Carrier', kind='relationship')
                    columns = [dict(name='n', type='INT64')]
                    records = []
                    for index, identifier in enumerate(ids):
                        witnessed = index == 0 or excluded_candidate_succeeds
                        records.append(dict(id=identifier, automatic_witness=witnessed,
                            registration=dict(registered=True, physical_reads=[read]),
                            query_results=[dict(verified_automatic_witness=witnessed,
                                planned=True, automatic_rewrite_success=witnessed,
                                output_contract_preserved=True, columns=columns,
                                baseline_columns=columns, introduced_reads=[read] if witnessed else [],
                                candidate_ids=[identifier] if witnessed else [])]))
                    return dict(compile_only=True, opens_database=False, executes_queries=False,
                        executes_fills=False, discovery_input='original_query_and_registered_fill_catalog',
                        attempted_all_raw_candidates=True, raw_candidate_count=2,
                        raw_candidate_ids=ids, candidates=records)

                with patch.object(hetionet, 'prepare_job', return_value=copy.deepcopy(job)), \
                     patch.object(hetionet.subprocess, 'run', side_effect=enumerate_raw), \
                     patch.object(hetionet.subprocess, 'check_output', return_value='mock-commit'), \
                     patch.object(hetionet, 'check', side_effect=certify), \
                     patch.object(hetionet, 'restrict_scope', wraps=hetionet.restrict_scope) as select_scope, \
                     patch.object(hetionet, 'render', return_value=('mock report', {})), \
                     patch.object(hetionet, 'prepare_measurement_plans', return_value=({}, {})) as compose, \
                     contextlib.redirect_stdout(io.StringIO()):
                    arguments = ['--history', str(history), '--engine', str(engine), '--output', str(output),
                                 '--verify-automatic-rewrites']
                    if not excluded_candidate_succeeds:
                        with self.assertRaisesRegex(ValueError, '1/2 original candidates'):
                            hetionet.main(arguments)
                        select_scope.assert_not_called()
                        compose.assert_not_called()
                        self.assertFalse((output / 'result.json').exists())
                        self.assertEqual(len(json.loads((output / 'raw-enumeration.json').read_text())
                                             ['candidates']), 2)
                    else:
                        hetionet.main(arguments)
                        select_scope.assert_called_once()
                        provenance = json.loads((output / 'provenance.json').read_text())
                        scope = provenance['automatic_rewrite_scope']
                        self.assertEqual(scope['raw_candidate_count'], 2)
                        self.assertEqual(scope['selected_candidate_count'], 1)
                        self.assertEqual(provenance['automatic_rewrite_readiness']['raw_candidate_count'], 2)
                        self.assertEqual(scope['selected_candidate_ids'],
                                         [c['id'] for c in scoped['candidates']])


if __name__ == "__main__":
    unittest.main()
