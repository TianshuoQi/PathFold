import copy
import json
import os
from pathlib import Path
import shutil
import struct
import tempfile
import unittest
from unittest.mock import patch

from selection import normalize_owned_baseline as module
from selection.hetionet_rewrite_rerun import clone_checked


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value))


def tracker(database, initial, maximum, removed, timestamps):
    folder = database / 'checkpoint'
    folder.mkdir(parents=True, exist_ok=True)
    (folder / 'vertex_tracker_Person.meta').write_bytes(
        struct.pack('<III', initial, maximum, len(removed)) + b''.join(struct.pack('<I', x) for x in removed))
    (folder / 'vertex_tracker_Person.ts').write_bytes(
        struct.pack('<I', len(timestamps)) + b''.join(struct.pack('<I', x) for x in timestamps))


def binary_schema(order=(0, 1), *, edge_mutable=True, suffix_value=0, primary_name='id'):
    """An independent complete stream following the documented C++ format."""
    q = lambda n: struct.pack('<Q', n)
    u = lambda n: struct.pack('<I', n)
    s = lambda x: q(len(x.encode())) + x.encode()
    def indexer(names):
        keys = q(len(names)) + b''.join(map(s, names))
        metadata = struct.pack('<QbQQQQ',0,4,len(names),0,0,0)
        return q(len(keys)) + keys + q(len(metadata)) + metadata
    vertex = (s('Person') + q(0)*2 + q(1) + struct.pack('<iB',14,0) + s(primary_name)
              + q(0)*3 + s('') + q(4096) + q(0))
    edges = []
    for edge in order:
        name = ('knows','likes')[edge]
        edges.append(u(edge)+s('Person')+s('Person')+s(name)+b'\0'+s('')
                     +bytes((int(edge_mutable),1))+u(2)*2+q(0)*5)
    archive = u(1)+vertex+u(len(edges))+b''.join(edges)+s('')+s('test')+s('')
    tombstones = q(32)+q(1)+q(1)+q(1)+q(1)+q(suffix_value)
    return indexer(['Person'])+indexer(['knows','likes'])+q(len(archive))+archive+tombstones*3


class FakeGuard:
    def __init__(self, binary):
        self.paths = [binary, binary.parent / 'libneug.so']
        self.hashes = {str(p): module.sha(p) for p in self.paths}
        self.digest = module.value_hash(self.hashes)

    def verify(self, full=False):
        if self.hashes != {str(p): module.sha(p) for p in self.paths}:
            raise ValueError('test engine changed')


class NormalizationTests(unittest.TestCase):
    def test_checkpoint_allocation_waits_for_delayed_writeback(self):
        pending = {'bytes': 4096, 'visible': 4096}

        def checkpoint(*args, **kwargs):
            pending['bytes'] = 8192
            return {'complete': True, 'process_status': 0}

        def flush(descriptor):
            pending['visible'] = pending['bytes']

        self.evidence.mkdir()
        with patch.object(module, 'run_batch', checkpoint), \
             patch.object(module.os, 'fsync', flush), \
             patch.object(module, 'allocation_snapshot',
                          lambda _: {'checkpoint/data': pending['visible']}):
            result = module.normalize_owned_clone(None, self.database, self.evidence,
                                                  guard=None, timeout=1)
        self.assertEqual(result['source_allocated_bytes'], 4096)
        self.assertEqual(result['normalized_baseline_allocated_bytes'], 8192)
        self.assertEqual(result['normalization_growth']['allocated_file_growth_bytes'], 4096)
        self.assertEqual(json.loads((self.evidence / 'checkpoint-allocation-after.json').read_text()),
                         {'checkpoint/data': 8192})

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / 'source'
        self.source.mkdir()
        (self.source / 'graph.yaml').write_text('schema:\n  vertex_types: [Person]\n  edge_types: [knows]\n')
        (self.source / 'schema').write_bytes(binary_schema())
        tracker(self.source, 2, 4, [1], [0, 0xFFFFFFFF])  # visible VIDs 0, 2
        (self.source / 'checkpoint/Person.keys').write_bytes(b'key0key1key2key3')
        (self.source / 'checkpoint/Person.deg').write_bytes(struct.pack('<IIII', 1, 0, 1, 0))
        (self.source / 'checkpoint/Person.nbr').write_bytes(b'one immutable edge identity and payload')
        self.measurement_root = self.root / 'experiment'
        self.database = self.measurement_root / 'baseline/database'
        self.database.parent.mkdir(parents=True)
        shutil.copytree(self.source, self.database)
        write_json(self.database / '.index-runtime-sandbox', {'source':str(self.source),'context':'test owned clone'})
        self.snapshot = module.database_snapshot(self.source)
        self.original = {'source':str(self.source),'source_snapshot':self.snapshot,
                         'clone_snapshot':module.database_snapshot(self.database)}
        self.marker = self.database.parent / 'clone-complete.json'
        write_json(self.marker,self.original)
        self.original_bytes = self.marker.read_bytes()
        self.evidence = self.database.parent / 'normalization'
        self.engine = self.root / 'engine'
        self.engine.mkdir()
        for name in ('libneug.so','benchmark_index_queries','estimate_index_queries'):
            (self.engine/name).write_text('frozen '+name)
        self.normalizer_calls = 0
        self.inspect_calls = 0

    def inspect(self, database, engine, folder, timeout):
        self.inspect_calls += 1
        folder.mkdir(parents=True)
        write_json(folder / 'source-statistics-input.json', {'database_path':str(database),'queries':[]})
        result = {'schema':{'types':['Person','knows']},'statistics':{'vertices':2,'edges':1,
            'vertex_type_statistics':[{'type_name':'Person','type_id':0,'count':2}],
            'total_vertex_count':2},
                  'ready_fill_indexes':[],'workload_query_samples':0}
        write_json(folder / 'source-statistics-output.json', result)
        return result

    def normalize(self, runner, database, folder, *, guard, timeout):
        self.normalizer_calls += 1
        before = module.allocation_snapshot(database)
        tracker(database,3,6,[1],[0xFFFFFFFF]*3)  # identical visible VIDs, compacted live timestamp
        with (database/'checkpoint/Person.keys').open('ab') as stream:
            stream.write(b'new dead capacity')
        with (database/'checkpoint/Person.deg').open('ab') as stream:
            stream.write(struct.pack('<II',0,0))
        after = module.allocation_snapshot(database)
        result = {'source_allocated_bytes':sum(before.values()),
                  'normalized_baseline_allocated_bytes':sum(after.values()),
                  'normalization_growth':module.allocation_growth(before,after)}
        write_json(folder/'baseline-normalization-input.json', {'database':str(database),
            'commands':['RETURN 1'],'queries':[],'runs':1,'warmup':0})
        write_json(folder/'baseline-normalization-output.json', {'complete':True,'queries':[]})
        write_json(folder/'baseline-normalization.json',result)
        return result

    def run_normalization(self, inspect=None, normalize=None):
        with patch.object(module,'EngineGuard',FakeGuard), \
             patch.object(module,'inspect_database',inspect or self.inspect), \
             patch.object(module,'normalize_owned_clone',normalize or self.normalize):
            return module.normalize_baseline(self.source,self.database,self.snapshot,self.evidence,
                engine=self.engine,measurement_root=self.measurement_root)

    def test_publish_preserves_prior_and_frozen_clone_checked_accepts(self):
        result = self.run_normalization()
        self.assertTrue(result['logical_graph_identity_unchanged'])
        self.assertEqual(0,result['workload_query_samples'])
        self.assertEqual(self.original_bytes,(self.evidence/'original-clone-complete.json').read_bytes())
        marker=module.read(self.marker)
        self.assertEqual(self.original['source_snapshot'],marker['source_snapshot'])
        self.assertEqual(result['normalized_snapshot'],marker['clone_snapshot'])
        self.assertEqual(marker,clone_checked(self.source,self.database,self.snapshot))
        self.assertEqual(1,self.normalizer_calls)
        self.assertEqual(2,self.inspect_calls)

    def test_resume_reads_verified_evidence_without_running_engine(self):
        initial=self.run_normalization()
        resumed=self.run_normalization(inspect=lambda *a: self.fail('unexpected inspect'),
                                       normalize=lambda *a,**k:self.fail('unexpected normalization'))
        self.assertEqual(initial,resumed)
        self.assertEqual(1,self.normalizer_calls)

    def test_changed_evidence_refused_on_resume(self):
        self.run_normalization()
        (self.evidence/'baseline-normalization-output.json').write_text('{}')
        with self.assertRaisesRegex(ValueError,'evidence changed'):
            self.run_normalization()

    def test_changed_engine_refused_on_resume(self):
        self.run_normalization()
        (self.engine/'libneug.so').write_text('changed engine')
        with self.assertRaisesRegex(ValueError,'implementation or engine changed'):
            self.run_normalization()

    def test_unrelated_measurement_root_cannot_bypass_measurement_check(self):
        self.measurement_root = self.root / 'unrelated'
        with self.assertRaisesRegex(ValueError, 'measurement root baseline/database'):
            self.run_normalization()
        self.assertEqual(0, self.normalizer_calls)

    def test_checkpoint_and_statistics_vertex_counts_must_match(self):
        def wrong_count(*args):
            result = self.inspect(*args)
            result['statistics']['vertex_type_statistics'][0]['count'] = 3
            result['statistics']['total_vertex_count'] = 3
            return result
        with self.assertRaisesRegex(ValueError, 'live VID count differs'):
            self.run_normalization(inspect=wrong_count)
        self.assertEqual(0, self.normalizer_calls)
        self.assertEqual(self.original_bytes, self.marker.read_bytes())

    def test_nonzero_live_timestamp_refused_even_if_source_count_could_match(self):
        tracker(self.database, 2, 4, [1], [7, 0xFFFFFFFF])
        with self.assertRaisesRegex(ValueError, 'Nonzero live timestamp'):
            module.graph_identity(self.database)

    def test_resume_detects_graph_mutation_with_restored_size_and_mtime(self):
        self.run_normalization()
        path = self.database / 'checkpoint/Person.nbr'
        prior = path.stat()
        payload = path.read_bytes()
        path.write_bytes(b'X' + payload[1:])
        os.utime(path, ns=(prior.st_atime_ns, prior.st_mtime_ns))
        with self.assertRaisesRegex(ValueError, 'Normalized graph content changed'):
            self.run_normalization()

    def test_resume_detects_source_mutation_with_restored_size_and_mtime(self):
        self.run_normalization()
        path = self.source / 'checkpoint/Person.nbr'
        prior = path.stat()
        payload = path.read_bytes()
        path.write_bytes(b'X' + payload[1:])
        os.utime(path, ns=(prior.st_atime_ns, prior.st_mtime_ns))
        with self.assertRaisesRegex(ValueError, 'Original source graph content changed'):
            self.run_normalization()

    def test_existing_measurement_and_wrong_ownership_refused_before_normalization(self):
        write_json(self.measurement_root/'baseline/validated.json',{})
        with self.assertRaisesRegex(ValueError,'after workload measurements'):
            self.run_normalization()
        (self.measurement_root/'baseline/validated.json').unlink()
        write_json(self.database/'.index-runtime-sandbox',{'source':str(self.root/'other')})
        with self.assertRaisesRegex(ValueError,'different source'):
            self.run_normalization()
        self.assertEqual(0,self.normalizer_calls)

    def test_unpublished_half_attempt_cannot_resume(self):
        self.evidence.mkdir()
        write_json(self.evidence/'normalization-manifest.json',{})
        with self.assertRaisesRegex(ValueError,'incomplete'):
            self.run_normalization()
        self.assertEqual(self.original_bytes,self.marker.read_bytes())

    def test_statistics_difference_leaves_original_marker(self):
        def changed(*args):
            value=self.inspect(*args)
            if self.inspect_calls==2:value['statistics']['edges']=2
            return value
        with self.assertRaisesRegex(ValueError,'statistics or schema changed'):
            self.run_normalization(inspect=changed)
        self.assertEqual(self.original_bytes,self.marker.read_bytes())
        self.assertTrue((self.evidence/'failure.json').exists())
        with self.assertRaisesRegex(ValueError,'incomplete'):
            self.run_normalization()

    def test_data_mutation_with_unchanged_counts_refused(self):
        def corrupt(*args,**kwargs):
            result=self.normalize(*args,**kwargs)
            path=self.database/'checkpoint/Person.nbr'
            data=path.read_bytes();path.write_bytes(b'X'+data[1:])
            return result
        with self.assertRaisesRegex(ValueError,'Unsupported graph serialization change'):
            self.run_normalization(normalize=corrupt)
        self.assertEqual(self.original_bytes,self.marker.read_bytes())

    def test_same_live_count_different_vids_refused(self):
        before=module.graph_identity(self.database)
        tracker(self.database,2,4,[1],[0xFFFFFFFF,0])  # VIDs 0, 3 instead of 0, 2
        after=module.graph_identity(self.database)
        with self.assertRaisesRegex(ValueError,'Visible VID sequence changed'):
            module.compare_graph_identity(before,after,self.database)

    def test_capacity_append_cannot_change_original_data_prefix(self):
        before=module.graph_identity(self.database)
        p=self.database/'checkpoint/Person.deg'
        p.write_bytes(struct.pack('<IIIIII',2,0,1,0,0,0))
        with self.assertRaisesRegex(ValueError,'Existing graph data bytes changed'):
            module.compare_graph_identity(before,module.graph_identity(self.database),self.database)

    def storage_schema(self):
        prop = lambda i, n, t: dict(property_id=i, property_name=n, property_type=t)
        integer = {'primitive_type':'DT_SIGNED_INT64'}
        string = {'string':{'var_char':{'max_length':32}}}
        schema = {'schema':{'vertex_types':[dict(type_name='Person', primary_keys=['id'], properties=[
            prop(0,'id',integer), prop(1,'score',integer), prop(2,'name',string)])],
            'edge_types':[dict(type_name='knows', properties=[prop(0,'weight',integer)],
                vertex_type_pair_relations=[dict(source_vertex='Person',destination_vertex='Person')])]}}
        for database in (self.source,self.database):
            (database/'graph.yaml').write_text(module.yaml.safe_dump(schema))
        return schema

    def write_both(self, name, payload):
        for database in (self.source,self.database):
            (database/name).write_bytes(payload)

    def compare_storage(self, before):
        return module.compare_graph_identity(before,module.graph_identity(self.database),
                                             self.database,self.source)

    def test_schema_bound_fixed_column_append_preserves_entire_original_capacity(self):
        self.storage_schema()
        path='checkpoint/vertex_table_Person.col_0'
        self.write_both(path,struct.pack('<qqqq',7,8,9,12345))
        before=module.graph_identity(self.database)
        with (self.database/path).open('ab') as stream:stream.write(struct.pack('<qq',91,92))
        checks=self.compare_storage(before)
        self.assertIn('typed_property_capacity_append_preserving_all_original_bytes',
                      [c.get('comparison') for c in checks])
        # Even a currently dead old slot must be preserved, not just live rows.
        (self.database/path).write_bytes(struct.pack('<qqqqqq',7,80,9,12345,91,92))
        with self.assertRaisesRegex(ValueError,'Existing graph data bytes changed'):
            self.compare_storage(before)

    def test_fixed_column_wrong_index_alignment_and_unknown_property_type_refused(self):
        schema=self.storage_schema()
        for name in ('checkpoint/vertex_table_Person.col_0','checkpoint/vertex_table_Person.col_99'):
            self.write_both(name,struct.pack('<qqqq',1,2,3,4))
        before=module.graph_identity(self.database)
        p=self.database/'checkpoint/vertex_table_Person.col_0'
        p.write_bytes(p.read_bytes()+b'x')
        with self.assertRaisesRegex(ValueError,'Misaligned property column'):
            self.compare_storage(before)
        p.write_bytes((self.source/p.relative_to(self.database)).read_bytes())
        p=self.database/'checkpoint/vertex_table_Person.col_99'
        p.write_bytes(p.read_bytes()+b'12345678')
        with self.assertRaisesRegex(ValueError,'Unsupported graph serialization change'):
            self.compare_storage(before)
        schema['schema']['vertex_types'][0]['properties'][1]['property_type']={'opaque':'unknown'}
        for database in (self.source,self.database):
            (database/'graph.yaml').write_text(module.yaml.safe_dump(schema))
        p.write_bytes((self.source/p.relative_to(self.database)).read_bytes())
        before=module.graph_identity(self.database)
        p=self.database/'checkpoint/vertex_table_Person.col_0'
        p.write_bytes(p.read_bytes()+b'12345678')
        with self.assertRaisesRegex(ValueError,'Unsupported graph serialization change'):
            self.compare_storage(before)

    def test_edge_column_and_statistics_capacity_must_agree_and_row_count_cannot_change(self):
        self.storage_schema()
        prefix='checkpoint/e_Person_knows_Person_data.col_0'
        stat='checkpoint/statistics_Person_knows_Person'
        self.write_both(prefix,struct.pack('<qq',10,20));self.write_both(stat,struct.pack('<QQ',2,2))
        before=module.graph_identity(self.database)
        (self.database/prefix).write_bytes(struct.pack('<qqqq',10,20,0,0))
        (self.database/stat).write_bytes(struct.pack('<QQ',4,2))
        checks=self.compare_storage(before)
        self.assertIn('edge_property_capacity_only_with_unchanged_row_count',
                      [c.get('comparison') for c in checks])
        for cap,count in ((4,3),(3,2),(4,1)):
            (self.database/stat).write_bytes(struct.pack('<QQ',cap,count))
            with self.subTest(cap=cap,count=count), self.assertRaises(ValueError):
                self.compare_storage(before)

    def string_files(self, *, invalid_item=False):
        self.storage_schema()
        prefix='checkpoint/vertex_table_Person.col_1'
        items=[(0,1),(1,1),(2,1),(3,0)]
        if invalid_item:items[2]=(99,1)
        self.write_both(prefix+'.items',b''.join(struct.pack('<Q',off+(length<<48)) for off,length in items))
        self.write_both(prefix+'.data',b'abc'+bytes(29))
        self.write_both(prefix+'.pos',struct.pack('<Q',3))
        return prefix

    def grow_string(self,prefix):
        with (self.database/(prefix+'.items')).open('ab') as stream:stream.write(bytes(16))
        with (self.database/(prefix+'.data')).open('ab') as stream:stream.write(bytes(16))

    def test_string_items_and_data_append_keep_exact_offsets_values_and_position(self):
        prefix=self.string_files();before=module.graph_identity(self.database)
        self.grow_string(prefix)
        checks=self.compare_storage(before)
        self.assertEqual(2,len([c for c in checks if c.get('comparison')==
            'verified_string_slots_equal_after_capacity_or_offset_normalization']))
        for suffix,offset in (('.items',0),('.data',1),('.pos',0)):
            p=self.database/(prefix+suffix);saved=p.read_bytes()
            p.write_bytes(saved[:offset]+b'X'+saved[offset+1:])
            with self.subTest(suffix=suffix),self.assertRaises(ValueError):self.compare_storage(before)
            p.write_bytes(saved)

    def test_empty_string_offsets_can_normalize_without_changing_any_slot_value(self):
        prefix=self.string_files()
        items=struct.pack('<QQQQ',1<<48,1+(1<<48),2+(1<<48),0)
        self.write_both(prefix+'.items',items)
        before=module.graph_identity(self.database)
        (self.database/(prefix+'.items')).write_bytes(items[:24]+struct.pack('<QQQ',3,3,3))
        with (self.database/(prefix+'.data')).open('ab') as stream:stream.write(bytes(16))
        checks=self.compare_storage(before)
        proof=next(c for c in checks if c.get('kind')=='capacity_contract' and c.get('relocated_slots'))
        self.assertEqual(1,proof['relocated_slots'])
        self.assertEqual(0,proof['relocated_nonempty_slots'])
        self.assertTrue(proof['all_original_slot_values_equal'])
        self.assertTrue(proof['new_slots_empty'])

    def test_nonempty_string_compaction_compares_each_original_slot_not_offset_or_multiset(self):
        prefix=self.string_files();before=module.graph_identity(self.database)
        (self.database/(prefix+'.items')).write_bytes(struct.pack('<QQQQQQ',
            10+(1<<48),11+(1<<48),12+(1<<48),13,13,13))
        (self.database/(prefix+'.data')).write_bytes(b'0123456789abc'+bytes(35))
        checks=self.compare_storage(before)
        proof=next(c for c in checks if c.get('kind')=='capacity_contract' and c.get('relocated_nonempty_slots'))
        self.assertEqual(3,proof['relocated_nonempty_slots'])
        # Same bag of strings, different VID binding: this must be rejected.
        (self.database/(prefix+'.items')).write_bytes(struct.pack('<QQQQQQ',
            11+(1<<48),10+(1<<48),12+(1<<48),13,13,13))
        with self.assertRaisesRegex(ValueError,'String value changed at slot 0'):
            self.compare_storage(before)

    def test_string_compaction_refuses_length_changes_nonempty_new_slots_and_unknown_position(self):
        prefix=self.string_files();before=module.graph_identity(self.database)
        original=(self.database/(prefix+'.items')).read_bytes()
        for name,items in (
            ('old_empty_to_nonempty',original[:24]+struct.pack('<Q',1<<48)+bytes(16)),
            ('new_nonempty',original+struct.pack('<QQ',1<<48,0)),
            ('invalid_new_empty_offset',original+struct.pack('<QQ',1000,0)),
            ('changed_length',struct.pack('<Q',2<<48)+original[8:]+bytes(16)),
        ):
            (self.database/(prefix+'.items')).write_bytes(items)
            with self.subTest(name=name),self.assertRaises(ValueError):self.compare_storage(before)
        (self.database/(prefix+'.items')).write_bytes(original+bytes(16))
        (self.database/(prefix+'.pos')).write_bytes(struct.pack('<Q',4))
        with self.assertRaisesRegex(ValueError,'String append position changed'):
            self.compare_storage(before)

    def test_string_slot_compaction_requires_original_source_for_exact_values(self):
        prefix=self.string_files();before=module.graph_identity(self.database)
        self.grow_string(prefix)
        with self.assertRaisesRegex(ValueError,'Original source required for string value proof'):
            module.compare_graph_identity(before,module.graph_identity(self.database),self.database)

    def test_string_pointer_cannot_become_valid_only_because_data_grew(self):
        prefix=self.string_files(invalid_item=True);before=module.graph_identity(self.database)
        self.grow_string(prefix)
        with (self.database/(prefix+'.data')).open('ab') as stream:stream.write(bytes(100))
        with self.assertRaisesRegex(ValueError,'original data extent'):self.compare_storage(before)

    @staticmethod
    def indexer_files(keys,capacity,slots):
        # Independent tiny writer for the documented GHash<int64_t>/linear-probe ABI.
        indices=[0xFFFFFFFF]*slots
        for vid,key in enumerate(keys):
            value=key & ((1<<64)-1)
            value=((value^(value>>30))*0xbf58476d1ce4e5b9)&((1<<64)-1)
            value=((value^(value>>27))*0x94d049bb133111eb)&((1<<64)-1)
            start=(value^(value>>31))%slots
            while indices[start]!=0xFFFFFFFF:start=(start+1)%slots
            indices[start]=vid
        # The independent fixtures use the first entries of the audited prime table.
        policy={13:6,17:7}[slots]
        return {'.keys':struct.pack('<'+'q'*capacity,*(keys+[0]*(capacity-len(keys)))),
                '.indices':struct.pack('<'+'I'*slots,*indices),
                '.meta':struct.pack('<iQQQ',14,len(keys),slots-1,policy)}

    def indexer_setup(self):
        self.storage_schema();prefix='checkpoint/indexer_vertex_map_Person'
        for suffix,payload in self.indexer_files([11,22,33,44],4,13).items():self.write_both(prefix+suffix,payload)
        before=module.graph_identity(self.database)
        for suffix,payload in self.indexer_files([11,22,33,44],6,17).items():
            (self.database/(prefix+suffix)).write_bytes(payload)
        return prefix,before

    def test_rehash_verifies_identical_oid_to_vid_lookup_not_slot_bytes(self):
        prefix,before=self.indexer_setup();checks=self.compare_storage(before)
        self.assertEqual(2,len([c for c in checks if c.get('comparison')==
            'verified_LFIndexer_rehash_with_identical_primary_key_to_VID_mapping']))
        p=self.database/(prefix+'.indices');raw=p.read_bytes();slots=list(struct.unpack('<17I',raw))
        occupied=[i for i,x in enumerate(slots) if x!=0xFFFFFFFF]
        slots[occupied[0]],slots[occupied[-1]]=slots[occupied[-1]],slots[occupied[0]]
        p.write_bytes(struct.pack('<17I',*slots))
        with self.assertRaisesRegex(ValueError,'lookup returns'):self.compare_storage(before)

    def test_rehash_rejects_duplicate_vid_missing_mapping_wrong_modulus_and_changed_keys(self):
        prefix,before=self.indexer_setup()
        original={suffix:(self.database/(prefix+suffix)).read_bytes() for suffix in ('.indices','.keys','.meta')}
        slots=list(struct.unpack('<17I',original['.indices']))
        occupied=[i for i,x in enumerate(slots) if x!=0xFFFFFFFF]
        variants=[]
        duplicate=slots[:];duplicate[occupied[0]]=duplicate[occupied[1]]
        variants.append(('.indices',struct.pack('<17I',*duplicate)))
        missing=slots[:];missing[occupied[-1]]=0xFFFFFFFF
        variants.append(('.indices',struct.pack('<17I',*missing)))
        variants.append(('.meta',struct.pack('<iQQQ',14,4,16,6)))
        variants.append(('.keys',struct.pack('<6q',11,22,333,44,0,0)))
        for suffix,payload in variants:
            p=self.database/(prefix+suffix);p.write_bytes(payload)
            with self.subTest(suffix=suffix),self.assertRaises(ValueError):self.compare_storage(before)
            p.write_bytes(original[suffix])

    def test_unknown_tracker_layout_refused(self):
        p=self.database/'checkpoint/vertex_tracker_Person.ts'
        p.write_bytes(struct.pack('<II',2,0))
        with self.assertRaisesRegex(ValueError,'Unknown vertex timestamp sequence layout'):
            module.graph_identity(self.database)

    def test_new_graph_file_refused(self):
        before=module.graph_identity(self.database)
        (self.database/'checkpoint/unknown_index.keys').write_bytes(b'x')
        with self.assertRaisesRegex(ValueError,'Graph file identity set changed'):
            module.compare_graph_identity(before,module.graph_identity(self.database),self.database)

    def test_only_proven_empty_schema_defaults_may_normalize(self):
        original = {'name':'test','store_type':'mutable_csr','schema':{'vertex_types':[
            {'type_name':'Person','primary_keys':['id']}], 'edge_types':[]}}
        normalized = copy.deepcopy(original)
        del normalized['store_type']
        normalized.update(id='', description='')
        normalized['schema']['vertex_types'][0]['description']=''
        self.assertEqual(module.checkpoint_schema_identity(original),
                         module.checkpoint_schema_identity(normalized))
        for path, value in [(('description',), 'new description'),
                (('schema','vertex_types',0,'primary_keys'), ['different_key']),
                (('schema','vertex_types',0,'description'), 'new vertex description'),
                (('unknown_field',), True)]:
            changed = copy.deepcopy(normalized)
            cursor = changed
            for key in path[:-1]:cursor=cursor[key]
            cursor[path[-1]]=value
            with self.subTest(path=path):
                self.assertNotEqual(module.checkpoint_schema_identity(original),
                                    module.checkpoint_schema_identity(changed))
        normalized['store_type']='immutable_csr'
        with self.assertRaisesRegex(ValueError,'Unsupported graph store_type'):
            module.checkpoint_schema_identity(normalized)

    def test_binary_schema_only_keyed_edge_record_order_may_change(self):
        before = module.binary_schema_identity(binary_schema())
        after = module.binary_schema_identity(binary_schema((1,0)))
        self.assertNotEqual(before['serialized_edge_order'], after['serialized_edge_order'])
        self.assertEqual(before['canonical_sha256'],after['canonical_sha256'])
        self.assertEqual(before['edge_schema_entries'],after['edge_schema_entries'])
        for changed in (binary_schema(edge_mutable=False),binary_schema(suffix_value=1),
                        binary_schema(primary_name='another_pk')):
            self.assertNotEqual(before['canonical_sha256'],
                                module.binary_schema_identity(changed)['canonical_sha256'])

    def test_binary_schema_unknown_or_duplicate_key_encodings_refused(self):
        for payload in (binary_schema()[:-1],binary_schema()+b'unknown',binary_schema((0,0)),
                        binary_schema().replace(struct.pack('<iB',14,0),struct.pack('<iB',99,0),1)):
            with self.subTest(length=len(payload)), self.assertRaises(ValueError):
                module.binary_schema_identity(payload)

    def test_full_publication_accepts_only_schema_serialization_defaults_and_map_order(self):
        def checkpoint(*args, **kwargs):
            result = self.normalize(*args, **kwargs)
            (self.database/'schema').write_bytes(binary_schema((1,0)))
            schema = module.yaml.safe_load((self.database/'graph.yaml').read_text())
            schema.update(id='',description='')
            (self.database/'graph.yaml').write_text(module.yaml.safe_dump(schema))
            return result
        completed = self.run_normalization(normalize=checkpoint)
        self.assertTrue(completed['logical_graph_identity_unchanged'])

    def test_source_change_after_clone_refused(self):
        (self.source/'schema').write_bytes(b'changed source')
        with self.assertRaisesRegex(ValueError,'Owned deployment changed'):
            self.run_normalization()
        self.assertEqual(0,self.normalizer_calls)

    def test_catalog_ready_or_query_sample_rejected(self):
        folder=self.root/'inspection'
        def fake_tool(binary,request,path,stem,timeout):
            path.mkdir(parents=True,exist_ok=True)
            if stem=='source-statistics':
                Path(request['schema_output']).write_text('types: [Person]\n')
                write_json(Path(request['stats_output']),{})
                return {'complete':True,'source_statistics_only':True,'queries':[],'registered_catalog_entries':[]}
            self.assertTrue(request['prepare_only'])
            self.assertEqual([],request['commands'])
            return {'complete':True,'prepare_only':True,'executes_queries':False,'queries':[{
                'id':'normalization:no-ready-index','ok':True,'plan_capture_ok':True,
                'plan_source':'opened_database_catalog','ready_fill_indexes':[{'state':'READY'}],'samples':[]}]}
        with patch.object(module,'run_tool',fake_tool):
            with self.assertRaisesRegex(ValueError,'READY FILLs'):
                module.inspect_database(self.database,self.engine,folder,30)


if __name__=='__main__':unittest.main()
