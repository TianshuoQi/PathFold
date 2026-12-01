"""Pure-file checks for actual empty native construction evidence."""
import copy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from myscripts.probe_native_index_readiness import (
    candidate_jobs, create_empty_database, expected_capacity, private_layout,
    main, process_classification, ready_inventory, summarize, verify_source_schema,
)
from myscripts.index_native_materialization import native_realizations


def fixture():
    candidate = dict(id='candidate', requires=[], columns=[], keys=['a', 'b'],
        nodes=[dict(binding='a', labels=['P']), dict(binding='b', labels=['P'])],
        source_query='MATCH (a:P)-[e:R]-(b:P) RETURN DISTINCT a,b',
        storage=dict(kind='edge', relationship_type='R'))
    branch = dict(target='R', value_columns=[], presence_column='seen', labels=['P', 'P'],
        ddl=['ALTER TABLE R ADD seen BOOL DEFAULT false;'],
        fill='FILL R(seen) FROM (MATCH(a:P)-[:R]-(b:P) RETURN DISTINCT a.id,b.id,true);')
    build = dict(branches=[branch], commands=[*branch['ddl'], branch['fill']])
    return dict(candidates=[candidate]), dict(candidate=build)


def raw_output(*, prepared=False):
    return dict(complete=True, prepare_only=prepared, executes_queries=not prepared,
        queries=[dict(id='ready-inventory', ok=True, plan_capture_ok=True,
            plan_source='opened_database_catalog', samples=[] if prepared else [dict(ok=True, row_count=1)],
            ready_fill_indexes=[dict(name='fill_R_seen_hash', table='R', table_id=1, state='READY',
                                    target_columns=['seen', '__neug_fill_state_n_rows_hash'])])])


class NativeReadinessProtocol(unittest.TestCase):
    def test_renderer_shared_typed_ddl_preserves_each_fill_and_command_bytes(self):
        candidate = dict(id='I-typed-carrier', kind=1, definition_key='typed-carrier',
            keys=['m', 'p'], nodes=[dict(binding='m', labels=['Post', 'Comment']),
                dict(binding='p', labels=['Person'])],
            columns=[dict(kind=1, type='INT64')],
            source_query='MATCH(m:Post:Comment)-[e:AUTHOR]->(p:Person) RETURN m,p,COUNT(*)',
            storage=dict(kind='edge', relationship_type='AUTHOR', unique_key=True))
        native, _, builds, rejected = native_realizations(dict(candidates=[candidate]),
            dict(Post='id', Comment='id', Person='id'))
        self.assertFalse(rejected)
        identifier = native['candidates'][0]['id']
        branch_a, branch_b = builds[identifier]['branches']
        self.assertEqual(branch_a['ddl'], branch_b['ddl'])
        self.assertNotEqual(branch_a['fill'], branch_b['fill'])
        job, = candidate_jobs(native, builds, [identifier])
        self.assertEqual(job['commands'], branch_a['ddl'] + [branch_a['fill'], branch_b['fill']])
        self.assertEqual(len(job['branches']), 2)
        # The schema is deduplicated, never the sequence of FILL operations.
        branch_b['fill'] = branch_a['fill']
        builds[identifier]['commands'][-1] = branch_a['fill']
        repeated, = candidate_jobs(native, builds, [identifier])
        self.assertEqual(repeated['commands'].count(branch_a['fill']), 2)
        builds[identifier]['commands'].pop()
        with self.assertRaisesRegex(ValueError, 'branch commands'):
            candidate_jobs(native, builds, [identifier])

    def test_existing_dangling_output_link_is_rejected_before_inputs_or_engines(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / 'output'
            destination = root / 'not-created'
            output.symlink_to(destination, target_is_directory=True)
            arguments = [value for name in ('native-enumeration', 'native-builds',
                'schema-binary', 'schema-proof', 'runner', 'library')
                for value in ('--' + name, str(root / 'missing-input'))]
            with self.assertRaisesRegex(ValueError, 'fresh'):
                main(arguments + ['--output', str(output), '--all'])
            self.assertTrue(output.is_symlink())
            self.assertFalse(destination.exists())

    def test_original_commands_and_candidate_identity_survive_dependency_closure(self):
        native, builds = fixture()
        other = copy.deepcopy(native['candidates'][0])
        other.update(id='dependent', requires=['candidate'])
        native['candidates'].append(other)
        builds['dependent'] = copy.deepcopy(builds['candidate'])
        builds['dependent']['branches'][0]['ddl'][0] += '\n// intentional bytes'
        builds['dependent']['commands'][0] += '\n// intentional bytes'
        before = copy.deepcopy((native, builds))
        job, = candidate_jobs(native, builds, ['dependent'])
        self.assertEqual(job['closure'], ['candidate', 'dependent'])
        self.assertEqual(job['commands'], builds['candidate']['commands'] + builds['dependent']['commands'])
        self.assertEqual((native, builds), before)
        self.assertEqual(job['branches'][-1]['owner'], 'dependent')

    def test_unknown_cycle_duplicate_or_rerendered_input_fails_before_execution(self):
        changes = [lambda n,b:n['candidates'][0].update(requires=['unknown']),
                   lambda n,b:n['candidates'][0].update(requires=['candidate']),
                   lambda n,b:n['candidates'].append(copy.deepcopy(n['candidates'][0])),
                   lambda n,b:b['candidate']['commands'].append('RETURN 1'),
                   lambda n,b:b['candidate']['commands'].__setitem__(1, b['candidate']['commands'][1] + ' ')]
        for change in changes:
            native, builds = fixture()
            change(native, builds)
            with self.subTest(change=change), self.assertRaises(ValueError):
                candidate_jobs(native, builds, ['candidate'])
        native, builds = fixture()
        for requested in (['missing'], ['candidate', 'candidate']):
            with self.assertRaises(ValueError):
                candidate_jobs(native, builds, requested)

    def test_capacity_counts_shared_relation_label_once_and_checks_before_opening(self):
        native, builds = fixture()
        job, = candidate_jobs(native, builds, ['candidate'])
        extra = dict(job['branches'][0], target='new', ddl=['CREATE REL TABLE new(FROM P TO P)'])
        job['branches'].extend([extra, dict(extra)])
        schema = dict(schema=dict(edge_types=[dict(type_name='R')]))
        self.assertEqual(expected_capacity(job, schema, dict(edge_label_frontier=254)), 255)
        with self.assertRaisesRegex(ValueError, 'capacity'):
            expected_capacity(job, schema, dict(edge_label_frontier=255))
        job['branches'][-1]['target'] = 'R'
        self.assertEqual(expected_capacity(job, schema, dict(edge_label_frontier=254)), 255)

    def test_schema_only_copy_cannot_copy_data_or_reuse_database(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            data = b'pinned serialized physical schema'
            hash_value = hashlib.sha256(data).hexdigest()
            with self.assertRaises(ValueError):
                create_empty_database(root / 'bad', data, 'wrong', 'audit')
            self.assertFalse((root / 'bad').exists())
            database = root / 'fresh'
            create_empty_database(database, data, hash_value, 'audit')
            self.assertEqual({p.name for p in database.iterdir()}, {'schema', 'checkpoint', '.index-runtime-sandbox'})
            self.assertEqual((database / 'schema').read_bytes(), data)
            self.assertEqual(list((database / 'checkpoint').iterdir()), [])
            self.assertEqual(json.loads((database / '.index-runtime-sandbox').read_text())['source_data_files_copied'], 0)
            with self.assertRaises(FileExistsError):
                create_empty_database(database, data, hash_value, 'other')

    def test_schema_provenance_rejects_business_fills_stale_snapshot_and_boolean_counts(self):
        with tempfile.TemporaryDirectory() as directory:
            schema = Path(directory) / 'schema'
            schema.write_bytes(b'schema')
            stat = schema.stat()
            proof = dict(status='passed', fills_executed=0, business_queries_executed=0,
                final_database_snapshot=[['schema', stat.st_size, stat.st_mtime_ns]],
                native_label_capacity=dict(edge_label_frontier=16, maximum_edge_label_frontier=255, label_bits=8))
            self.assertEqual(verify_source_schema(schema, proof)['edge_label_frontier'], 16)
            for mutation in (lambda p:p.update(fills_executed=1),
                             lambda p:p.update(business_queries_executed=False),
                             lambda p:p.update(status='running'),
                             lambda p:p['final_database_snapshot'][0].__setitem__(2, 0),
                             lambda p:p['native_label_capacity'].update(edge_label_frontier=True)):
                changed = copy.deepcopy(proof)
                mutation(changed)
                with self.assertRaises(ValueError):
                    verify_source_schema(schema, changed)

    def test_ready_inventory_requires_real_opened_catalog_complete_owned_branches(self):
        native, builds = fixture()
        job, = candidate_jobs(native, builds, ['candidate'])
        for prepared in (False, True):
            inventory = ready_inventory(raw_output(prepared=prepared), job['branches'], prepared=prepared)
            self.assertEqual(inventory[0]['owner'], 'candidate')
            self.assertEqual(inventory[0]['private_columns'], ['__neug_fill_state_n_rows_hash'])
        mutations = [lambda r:r.update(complete=False), lambda r:r.update(prepare_only=True),
            lambda r:r['queries'][0].update(plan_source='metadata_only'),
            lambda r:r['queries'][0].update(samples=[]),
            lambda r:r['queries'][0].update(ready_fill_indexes=[]),
            lambda r:r['queries'][0]['ready_fill_indexes'][0].update(state='BUILDING'),
            lambda r:r['queries'][0]['ready_fill_indexes'][0].update(table='unrelated'),
            lambda r:r['queries'][0]['ready_fill_indexes'][0].update(target_columns=['seen', 'unowned']),
            lambda r:r['queries'][0]['ready_fill_indexes'][0].update(target_columns=['seen', 'seen'])]
        for mutation in mutations:
            raw = raw_output()
            mutation(raw)
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                ready_inventory(raw, job['branches'], prepared=False)
        raw = raw_output(prepared=True)
        raw['queries'][0]['samples'] = [dict(ok=True)]
        with self.assertRaises(ValueError):
            ready_inventory(raw, job['branches'], prepared=True)

    def test_private_state_is_physical_int64_and_must_match_independent_layout(self):
        native, builds = fixture()
        job, = candidate_jobs(native, builds, ['candidate'])
        inventory = ready_inventory(raw_output(), job['branches'], prepared=False)
        schema = dict(schema=dict(edge_types=[dict(type_name='R', properties=[
            dict(property_name='seen', property_type=dict(primitive_type='DT_BOOL')),
            dict(property_name='__neug_fill_state_n_rows_hash', property_type=dict(primitive_type='DT_SIGNED_INT64'))])]))
        checked = private_layout(inventory, job['branches'], {'candidate': native['candidates'][0]}, schema)
        self.assertEqual(checked[0]['private_types'], ['INT64'])
        for variant in ('missing', 'wrong-type'):
            changed = copy.deepcopy(schema)
            if variant == 'missing':
                changed['schema']['edge_types'][0]['properties'].pop()
            else:
                changed['schema']['edge_types'][0]['properties'][-1]['property_type']['primitive_type'] = 'DT_DOUBLE'
            with self.assertRaises(ValueError):
                private_layout(inventory, job['branches'], {'candidate': native['candidates'][0]}, changed)

    def test_only_known_maintenance_rejection_is_classified_as_rejection(self):
        error = 'Cannot register READY FILL index x: PatternMaterializedIndex: no compatible maintenance strategy'
        self.assertEqual(process_classification(1, False, error), 'rejected_actual_maintainer_strategy')
        for code, timeout, message, expected in [
            (0, False, '', 'process_passed'),
            (-9, True, error, 'inconclusive_timeout'),
            (-9, False, error, 'inconclusive_signal'),
            (1, False, 'std::bad_alloc', 'inconclusive_resource_failure'),
            (1, False, 'unknown assertion', 'inconclusive_execution_failure')]:
            self.assertEqual(process_classification(code, timeout, message), expected)

    def test_complete_rejection_report_is_not_an_admitted_pool_or_zero_benefit_claim(self):
        rows = [dict(id='a', status='accepted_empty_native_ready'),
                dict(id='b', status='rejected_actual_maintainer_strategy')]
        report = summarize(['a', 'b'], rows)
        self.assertTrue(report['complete'])
        self.assertEqual(report['status'], 'not_passed')
        self.assertFalse(report['candidate_exclusion_applied'])
        self.assertFalse(report['uses_prices_for_eligibility'])
        for requested in (['a'], ['b', 'a'], ['a', 'b', 'c']):
            with self.assertRaises(ValueError):
                summarize(requested, rows)


if __name__ == '__main__':
    unittest.main()
