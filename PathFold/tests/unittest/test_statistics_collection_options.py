"""Resource policy and evidence controls; no database is opened by these tests."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from myscripts.statistics_collection_options import DEFAULTS, LEGACY_FIELDS, canonical_limits, job_fields
from myscripts import index_runtime_batches as batches
from myscripts import measure_index_runtime as runtime
from selection.runtime_statistics_policy import source_policy, verify_policy, verify_runtime_options
from selection import normalize_owned_baseline as normalization

class StatisticsOptions(unittest.TestCase):
    def test_defaults_zero_uint64_and_strict_numeric_types(self):
        self.assertEqual(job_fields(None), {})
        self.assertEqual(canonical_limits({}), DEFAULTS)
        self.assertEqual(canonical_limits({'edge_visits':0})['edge_visits'],0)
        self.assertEqual(canonical_limits({'edge_visits':2**64-1})['edge_visits'],2**64-1)
        self.assertEqual(canonical_limits({'property_vertex_visits':5_000_000})['property_vertex_visits'],5_000_000)
        self.assertEqual(canonical_limits({'property_max_distinct_values':0})['property_max_distinct_values'],0)
        for value in ([],True,{'extra':1},{'edge_visits':True},{'edge_visits':-1},
                      {'edge_visits':1.0},{'edge_visits':'1'},{'edge_visits':2**64}):
            with self.subTest(value=value), self.assertRaises(ValueError): canonical_limits(value)

    def test_archived_three_field_policy_remains_verifiable_without_rewriting_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            source=Path(tmp);(source/'prepare').mkdir()
            legacy={k:DEFAULTS[k] for k in LEGACY_FIELDS}
            path=source/'prepare/statistics.json'
            path.write_text(json.dumps({'degree_statistics':{'version':1,
                'scope':'visible_typed_directed_endpoint_degrees','complete':True,
                'collection_budget':legacy}}))
            before=path.read_bytes()
            policy=source_policy(source)
            self.assertEqual(policy['limits'],legacy)
            self.assertEqual(verify_policy(policy),DEFAULTS)
            old={'statistics_collection_limits':legacy}
            verify_runtime_options(dict(old,runtime_statistics_policy=policy),old,old)
            self.assertEqual(path.read_bytes(),before)
            with self.assertRaises(ValueError):
                verify_runtime_options(dict(old,runtime_statistics_policy=policy),old,
                    job_fields({'property_vertex_visits':1}))

    def test_source_policy_never_uses_queries_and_detects_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            source=Path(tmp);(source/'prepare').mkdir()
            path=source/'prepare/statistics.json'
            path.write_text(json.dumps({'degree_statistics':{'version':1,
                'scope':'visible_typed_directed_endpoint_degrees','complete':False,
                'collection_budget':DEFAULTS}}))
            policy=source_policy(source)
            self.assertEqual(verify_policy(policy),DEFAULTS)
            self.assertFalse(policy['derived_statistics_completeness_claimed'])
            path.write_text(path.read_text()+' ')
            with self.assertRaises(ValueError):verify_policy(policy)
            path.write_text('{"degree_statistics":{},"degree_statistics":{}}')
            with self.assertRaises(ValueError):source_policy(source)

    def test_run_batch_binds_resource_policy_to_job_and_checkpoint(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder=Path(tmp); limits={**DEFAULTS,'edge_visits':0}
            def run(cmd,**kwargs):
                request=json.loads(Path(cmd[1]).read_text())
                Path(cmd[2]).write_text(json.dumps({'complete':True,'queries':[],
                    **job_fields(request.get('statistics_collection_limits'))}))
                return type('Process',(),{'returncode':0})()
            with patch.object(runtime.subprocess,'run',side_effect=run) as mocked:
                runtime.run_batch(Path('/not-a-runner'),folder,[],folder,'one',cache_context='fixed',
                                  statistics_collection_limits=limits)
                self.assertEqual(json.loads((folder/'one-input.json').read_text())['statistics_collection_limits'],limits)
                with self.assertRaisesRegex(ValueError,'checkpoint'):
                    runtime.run_batch(Path('/not-a-runner'),folder,[],folder,'one',cache_context='fixed',resume=True,
                                      statistics_collection_limits=DEFAULTS)
                self.assertEqual(mocked.call_count,1)

    def test_batch_and_individual_evidence_keep_identical_limits(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder=Path(tmp);limits={**DEFAULTS,'pair_vertex_visits':7}
            class FakeProcess:
                def __init__(self,cmd,**kw):
                    request=json.loads(Path(cmd[1]).read_text())
                    self.job=request
                    Path(cmd[2]).write_text(json.dumps({'complete':True,
                        'queries':[{'id':q['id'],'ok':True,'samples':[]} for q in request['queries']],
                        **job_fields(request.get('statistics_collection_limits'))}))
                def poll(self):return 0
                def kill(self):raise AssertionError('Unexpected kill')
                def wait(self):return 0
            entries=[{'stem':'a','query':{'id':'q1','cypher':'RETURN 1'}},
                     {'stem':'b','query':{'id':'q2','cypher':'RETURN 2'}}]
            with patch.object(batches.subprocess,'Popen',side_effect=FakeProcess):
                result=batches.collect_read_jobs('/not-a-runner',folder,entries,folder,batch_size=2,
                    cache_context='fixed',statistics_collection_limits=limits)
            for stem in ('a','b'):
                self.assertEqual(result[stem]['statistics_collection_limits'],limits)
                self.assertEqual(json.loads((folder/(stem+'-input.json')).read_text())['statistics_collection_limits'],limits)
            request=json.loads(next(folder.glob('read-batch-*-input.json')).read_text())
            self.assertEqual(request['statistics_collection_limits'],limits)
            with patch.object(batches.subprocess,'Popen',side_effect=AssertionError('Do not run')),self.assertRaisesRegex(ValueError,'checkpoint'):
                batches.collect_read_jobs('/not-a-runner',folder,entries,folder,cache_context='fixed',resume=True,
                    statistics_collection_limits=DEFAULTS)

    def test_normalization_export_and_catalog_check_receive_same_limits(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder=Path(tmp);limits={**DEFAULTS,'edge_visits':0};calls=[]
            def tool(binary,request,where,stem,timeout):
                calls.append(request)
                if stem=='source-statistics':
                    Path(request['schema_output']).write_text('{}')
                    Path(request['stats_output']).write_text(json.dumps({'degree_statistics':{'collection_budget':limits}}))
                    return {'complete':True,'source_statistics_only':True,'queries':[], 'registered_catalog_entries':[]}
                return {'complete':True,'prepare_only':True,'executes_queries':False,
                    'statistics_collection_limits':limits,'queries':[{'id':'normalization:no-ready-index',
                    'ok':True,'plan_capture_ok':True,'plan_source':'opened_database_catalog',
                    'ready_fill_indexes':[],'samples':[]}]}
            with patch.object(normalization,'run_tool',side_effect=tool):
                normalization.inspect_database(folder,folder,folder/'inspection',1,limits)
            self.assertEqual([c['statistics_collection_limits'] for c in calls],[limits,limits])


    def test_runtime_report_rejects_missing_changed_or_unconfigured_budget(self):
        with tempfile.TemporaryDirectory() as tmp:
            source=Path(tmp);(source/'prepare').mkdir()
            (source/'prepare/statistics.json').write_text(json.dumps({'degree_statistics':{
                'version':1,'scope':'visible_typed_directed_endpoint_degrees','complete':True,
                'collection_budget':DEFAULTS}}))
            config={'runtime_statistics_policy':source_policy(source),**job_fields(DEFAULTS)}
            verify_runtime_options(config,job_fields(DEFAULTS),job_fields(DEFAULTS))
            verify_runtime_options({}, {}, {})
            for wrong in ({},job_fields({'edge_visits':1}),
                          {'statistics_collection_limits':{'edge_visits':25_000_000}},
                          {'statistics_collection_limits':{**DEFAULTS,'edge_visits':25_000_000.0}}):
                with self.subTest(wrong=wrong), self.assertRaises(ValueError):
                    verify_runtime_options(config,job_fields(DEFAULTS),wrong)
            with self.assertRaises(ValueError):verify_runtime_options({},job_fields(DEFAULTS),job_fields(DEFAULTS))

    def test_complete_runner_must_echo_the_requested_policy(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder=Path(tmp)
            def run(cmd,**kw):
                Path(cmd[2]).write_text(json.dumps({'complete':True,'queries':[]}))
                return type('Process',(),{'returncode':0})()
            with patch.object(runtime.subprocess,'run',side_effect=run), self.assertRaisesRegex(ValueError,'policy differs'):
                runtime.run_batch(Path('/not-a-runner'),folder,[],folder,'missing-policy',statistics_collection_limits=DEFAULTS)
            class WrongPolicyProcess:
                def __init__(self,cmd,**kw):
                    self.killed=False
                    Path(cmd[2]).write_text(json.dumps({'complete':True,'queries':[],
                        **job_fields({'edge_visits':0})}))
                def poll(self):return 0
                def kill(self):self.killed=True
                def wait(self):return 0
            with patch.object(batches.subprocess,'Popen',side_effect=WrongPolicyProcess), self.assertRaisesRegex(ValueError,'policy differs'):
                batches.collect_read_jobs('/not-a-runner',folder,[{'stem':'bad','query':{'id':'q','cypher':'RETURN 1'}}],
                    folder,statistics_collection_limits=DEFAULTS)

    def test_source_rejects_partial_wrong_version_and_noninteger_budgets(self):
        with tempfile.TemporaryDirectory() as tmp:
            source=Path(tmp);(source/'prepare').mkdir();path=source/'prepare/statistics.json'
            for version,limits in ((True,DEFAULTS),(2,DEFAULTS),(1,{'edge_visits':1}),
                                   (1,{**DEFAULTS,'vertex_slots':'20000000'})):
                path.write_text(json.dumps({'degree_statistics':{'version':version,
                    'scope':'visible_typed_directed_endpoint_degrees','collection_budget':limits}}))
                with self.subTest(version=version,limits=limits),self.assertRaises(ValueError):source_policy(source)

if __name__=='__main__':unittest.main()
