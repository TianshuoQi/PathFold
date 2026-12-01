"""Verify and publish a common index-free checkpoint baseline on an owned clone.

This preparation tool does not generate candidates, estimate or select plans,
run workload queries, or change an experiment manifest. It supports the current
little-endian uint32 VertexTimestamp checkpoint format and fails closed on
unrecognized graph-file changes. Existing clone provenance is retained in full.
"""
from __future__ import annotations

import argparse
from array import array
from contextlib import contextmanager, ExitStack
import fcntl
import hashlib
import json
import mmap
import os
from pathlib import Path
import re
import struct
import subprocess
import sys
import time

import yaml

from .hetionet_implicit_campaign import database_snapshot, require_snapshot
from .runtime_statistics_policy import source_policy, verify_policy
from myscripts.statistics_collection_options import canonical_limits, job_fields
from myscripts.measure_index_runtime import (
    EngineGuard, allocation_growth, allocation_snapshot, run_batch, STORAGE_BASELINE,
)

VERSION = 1
IGNORED_GRAPH_FILES = {'.index-runtime-sandbox', 'neugdb.lock'}
APPENDABLE_SUFFIXES = {'.keys', '.deg', '.snbr'}


def settled_allocation_snapshot(database):
    """Flush owned checkpoint files before observing ext4 allocated blocks."""
    database = Path(database)
    for path in database.rglob('*'):
        if path.is_file():
            descriptor = os.open(path, os.O_RDONLY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
    return allocation_snapshot(database)


def normalize_owned_clone(runner, sandbox, folder, *, guard, timeout,
                          statistics_collection_limits=None):
    """Record settled checkpoint allocation, retaining both per-file snapshots."""
    if not (Path(sandbox) / '.index-runtime-sandbox').is_file():
        raise ValueError('Writable normalization requires an explicitly owned clone')
    before = settled_allocation_snapshot(sandbox)
    result = run_batch(runner, sandbox, [], folder, 'baseline-normalization',
        commands=['RETURN 1'], runs=1, warmup=0, guard=guard, timeout=timeout,
        statistics_collection_limits=statistics_collection_limits)
    require(result.get('complete') and result['process_status'] == 0,
            'Index-free clone normalization failed; index storage is unknown')
    after = settled_allocation_snapshot(sandbox)
    record = dict(policy=STORAGE_BASELINE, index_storage_bytes=0,
        source_allocated_bytes=sum(before.values()),
        normalized_baseline_allocated_bytes=sum(after.values()),
        normalization_growth=allocation_growth(before, after),
        commands=['RETURN 1'], changes_original_database=False,
        allocation_observation='per_file_fsync_before_st_blocks')
    atomic_json(Path(folder) / 'checkpoint-allocation-before.json', before)
    atomic_json(Path(folder) / 'checkpoint-allocation-after.json', after)
    atomic_json(Path(folder) / 'baseline-normalization.json', record)
    return record
CPP_CONTRACT = (
    'src/storages/graph/vertex_timestamp.cc',
    'include/neug/storages/graph/vertex_timestamp.h',
    'include/neug/utils/property/types.h',
    'src/storages/graph/schema.cc',
    'src/storages/graph/property_graph.cc',
    'include/neug/utils/id_indexer.h',
    'include/neug/utils/serialization/in_archive.h',
    'include/neug/utils/serialization/out_archive.h',
    'include/neug/common/types.h',
    'src/utils/property/property.cc',
    'src/utils/property/types.cc',
    'src/utils/bitset.cc',
    'include/neug/storages/file_names.h',
    'include/neug/utils/property/column.h',
    'include/neug/utils/property/property.h',
    'include/neug/utils/mmap_array.h',
    'src/utils/property/column.cc',
    'src/utils/property/table.cc',
    'src/storages/graph/vertex_table.cc',
    'src/storages/graph/edge_table.cc',
    'src/utils/file_utils.cc',
    'third_party/flat_hash_map/flat_hash_map.hpp',
)


def read(path):
    return json.loads(Path(path).read_text())


def require(condition, message):
    if not condition:
        raise ValueError(message)


def sha(path, limit=None):
    digest = hashlib.sha256()
    remaining = limit
    with Path(path).open('rb') as stream:
        while remaining is None or remaining > 0:
            chunk = stream.read(1 << 20 if remaining is None else min(1 << 20, remaining))
            if not chunk:
                require(remaining in (None, 0), 'File shortened while hashing: ' + str(path))
                break
            digest.update(chunk)
            if remaining is not None:
                remaining -= len(chunk)
    return digest.hexdigest()


def value_hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def atomic_json(path, value):
    path = Path(path)
    temporary = path.with_name(path.name + '.tmp')
    with temporary.open('x') as stream:
        json.dump(value, stream, indent=2, sort_keys=True)
        stream.write('\n')
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)
    fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def timestamp_identity(meta_path, ts_path):
    """Canonical visible VID sequence for a closed, committed checkpoint.

    VertexTimestamp::{load_meta,load_ts,Dump,Compact} use uint32 fields. IDs
    below init are live except the explicit removed set. Later IDs are live
    unless their timestamp is DELETED_TIMESTAMP=UINT32_MAX. Checkpoint Dump
    resets live timestamps to zero and may move init. Nonzero live timestamps
    are refused: source counts at MAX_TIMESTAMP cannot prove their visibility
    at the transaction's actual read timestamp.
    """
    require(sys.byteorder == 'little', 'Unsupported checkpoint endianness')
    require(array('I').itemsize == 4, 'Unsupported uint32 checkpoint ABI')
    meta = Path(meta_path).read_bytes()
    require(len(meta) >= 12, 'Truncated vertex tracker metadata')
    initial, maximum, removed_count = struct.unpack_from('<III', meta)
    require(initial <= maximum and len(meta) == 12 + 4 * removed_count,
            'Unknown vertex tracker metadata layout')
    removed = [x[0] for x in struct.iter_unpack('<I', meta[12:])]
    require(len(set(removed)) == len(removed) and all(x < initial for x in removed),
            'Invalid removed VID set')
    ts_path = Path(ts_path)
    require(ts_path.is_file(), 'Missing vertex timestamp sequence')
    require(ts_path.stat().st_size == 4 + 4 * (maximum - initial),
            'Unknown vertex timestamp sequence layout')
    removed = set(removed)
    digest = hashlib.sha256()
    buffer = array('I')
    count, highest = 0, None

    def emit(vid):
        nonlocal count, highest
        buffer.append(vid)
        count += 1
        highest = vid
        if len(buffer) == 16384:
            digest.update(buffer.tobytes())
            del buffer[:]

    for vid in range(initial):
        if vid not in removed:
            emit(vid)
    with ts_path.open('rb') as stream:
        declared = struct.unpack('<I', stream.read(4))[0]
        require(declared == maximum - initial, 'Timestamp capacity header differs')
        vid = initial
        while data := stream.read(65536):
            require(len(data) % 4 == 0, 'Truncated timestamp entry')
            for (timestamp,) in struct.iter_unpack('<I', data):
                require(timestamp in (0, 0xFFFFFFFF),
                        'Nonzero live timestamp in a purported closed checkpoint')
                if timestamp != 0xFFFFFFFF:
                    emit(vid)
                vid += 1
        require(vid == maximum, 'Timestamp sequence length differs')
    digest.update(buffer.tobytes())
    return dict(format='little_endian_uint32_vertex_timestamp_v1', initial=initial,
        capacity=maximum, removed_count=len(removed), live_count=count, highest_live_vid=highest,
        visible_vid_sequence_sha256=digest.hexdigest(),
        raw_meta_sha256=sha(meta_path), raw_timestamp_sha256=sha(ts_path))


def verify_vertex_visibility(identity, inspection):
    """Match the exact checkpoint VID sets to all source vertex counts."""
    rows = inspection['statistics'].get('vertex_type_statistics')
    require(isinstance(rows, list), 'Missing source vertex visibility counts')
    counts = {}
    for row in rows:
        label, count = row.get('type_name'), row.get('count')
        require(isinstance(label, str) and label not in counts
                and type(count) is int and count >= 0,
                'Malformed or duplicate source vertex visibility count')
        counts[label] = count
    require(set(counts) == set(identity['trackers']), 'Source vertex labels and tracker labels differ')
    require(all(count == identity['trackers'][label]['live_count'] for label, count in counts.items()),
            'Checkpoint live VID count differs from source statistics')
    total = inspection['statistics'].get('total_vertex_count')
    require(type(total) is int and total == sum(counts.values()), 'Source total vertex count differs')
    return dict(visibility_contract='Only timestamp 0 is live; UINT32_MAX is deleted; all other timestamps refused',
                counts_by_label=counts, total_vertex_count=total,
                source_counts_equal_exact_checkpoint_vid_sets=True)


def binary_schema_identity(payload):
    """Parse the current x86-64 schema stream; normalize only unordered-map order.

    All bytes outside the edge-schema map, and every complete keyed map entry,
    remain significant. There is no search for plausible record delimiters.
    Unknown type IDs, extra-info encodings, sizes and trailing bytes fail closed.
    """
    require(sys.byteorder == 'little' and struct.calcsize('P') == 8,
            'Unsupported binary schema ABI')
    position = 0

    def take(size):
        nonlocal position
        require(0 <= size <= len(payload) - position, 'Truncated binary schema')
        result = payload[position:position + size]
        position += size
        return result

    def integer(code='Q'):
        return struct.unpack('<' + code, take(struct.calcsize('<' + code)))[0]

    def count():
        result = integer()
        require(result <= len(payload) - position, 'Invalid binary schema collection length')
        return result

    def string():
        return take(count()).decode('utf-8')

    def boolean():
        require(integer('B') in (0, 1), 'Unknown binary schema boolean')

    def datatype(depth=0):
        require(depth < 32, 'Binary schema type nesting limit')
        type_id, extra = integer('i'), integer('B')
        require(type_id in {0,1,2,10,11,12,13,14,15,18,22,23,25,27,28,29,30,31,100,101,200,201,202,203}
                and extra in (0,1), 'Unknown binary schema type encoding')
        if extra:
            if type_id == 25:
                integer()
            elif type_id == 101:
                datatype(depth + 1)
            elif type_id == 100:
                for _ in range(count()):datatype(depth + 1)
            else:
                raise ValueError('Unknown binary schema extra type encoding')

    def property_value():
        type_id = integer('i')
        widths = {203:0,10:1,13:4,30:4,14:8,31:8,22:4,23:8,15:4,18:8,27:16}
        if type_id == 25:
            string()
        else:
            require(type_id in widths, 'Unsupported binary schema default value')
            take(widths[type_id])

    def vector(reader):
        return [reader() for _ in range(count())]

    def indexer():
        length = integer()
        end = position + length
        names = vector(string)
        require(position == end and len(set(names)) == len(names), 'Unknown label indexer key encoding')
        require(integer() == 41, 'Unknown label indexer metadata encoding')
        integer();integer('b')
        elements, slots, indices, distances = (integer() for _ in range(4))
        require(elements == len(names), 'Label indexer count differs')
        take(indices);take(distances)  # label_t and int8_t are one byte.
        return names

    vertices, edges = indexer(), indexer()
    archive_length = integer()
    archive_end = position + archive_length
    vertex_count = integer('I')
    require(vertex_count == len(vertices), 'Binary vertex schema count differs')
    for expected in vertices:
        require(string() == expected, 'Binary vertex schema label differs')
        vector(datatype);vector(string)
        for _ in range(count()):
            datatype();string();integer()  # primary key(type,name,index)
        vector(lambda: integer('I'));vector(property_value)
        string();integer();vector(boolean)
    edge_count = integer('I')
    map_start = position
    entries, descriptions, order = {}, {}, []
    for _ in range(edge_count):
        start = position
        key = integer('I')
        src, dst, label = string(), string(), string()
        require(src in vertices and dst in vertices and label in edges, 'Unknown binary edge-schema label')
        require(key == ((vertices.index(src) << 16) | (vertices.index(dst) << 8) | edges.index(label))
                and key not in entries, 'Invalid or duplicate binary edge-schema key')
        boolean();string();boolean();boolean()
        require(integer('I') in (0,1,2) and integer('I') in (0,1,2), 'Unknown binary edge strategy')
        vector(datatype);vector(string);vector(lambda: integer('I'));vector(property_value);vector(boolean)
        entries[key] = payload[start:position]
        descriptions[str(key)] = dict(source=src,destination=dst,edge=label,
            payload_sha256=hashlib.sha256(entries[key]).hexdigest())
        order.append(key)
    map_end = position
    string();string();string()  # graph description, name, id
    require(position == archive_end, 'Unknown binary schema archive suffix')
    for _ in range(3):
        require(integer() == 32, 'Unknown binary schema tombstone metadata')
        size, words, capacity, capacity_words = (integer() for _ in range(4))
        require(size <= capacity and words == (size + 63)//64 and capacity_words >= words,
                'Unknown binary schema tombstone capacity')
        take(words * 8)
    require(position == len(payload), 'Unknown binary schema trailing bytes')
    canonical = payload[:map_start] + b''.join(entries[key] for key in sorted(entries)) + payload[map_end:]
    return dict(format='little_endian_size64_label8_schema_v1',
        canonical_sha256=hashlib.sha256(canonical).hexdigest(),
        invariant_prefix_sha256=hashlib.sha256(payload[:map_start]).hexdigest(),
        invariant_suffix_sha256=hashlib.sha256(payload[map_end:]).hexdigest(),
        edge_schema_entries=descriptions, serialized_edge_order=order,
        edge_map_start=map_start, edge_map_end=map_end)


def graph_identity(database):
    database = Path(database)
    require((database / 'graph.yaml').is_file() and (database / 'schema').is_file(),
            'Missing graph schema files')
    files = {}
    for path in sorted(database.rglob('*')):
        require(not path.is_symlink(), 'Graph contains a symbolic link: ' + str(path))
        if not path.is_file():
            continue
        name = str(path.relative_to(database))
        if name in IGNORED_GRAPH_FILES:
            continue
        stat = path.stat()
        files[name] = dict(size=stat.st_size, sha256=sha(path))
        require(path.stat().st_size == stat.st_size and path.stat().st_mtime_ns == stat.st_mtime_ns,
                'Graph changed while reading: ' + name)
    trackers = {}
    for path in sorted((database / 'checkpoint').glob('vertex_tracker_*.meta')):
        label = path.name[len('vertex_tracker_'):-len('.meta')]
        trackers[label] = timestamp_identity(path, path.with_suffix('.ts'))
    require(trackers, 'No supported vertex tracker files')
    ts_files = {str(path.relative_to(database)) for path in (database / 'checkpoint').glob('vertex_tracker_*.ts')}
    require(ts_files == {'checkpoint/vertex_tracker_' + label + '.ts' for label in trackers},
            'Unpaired vertex timestamp file')
    return dict(files=files, trackers=trackers,
        binary_schema=binary_schema_identity((database / 'schema').read_bytes()),
        schema=yaml.safe_load((database / 'graph.yaml').read_text()))


def checkpoint_schema_identity(value):
    """Only the explicit Schema::Load/Dump default-field equivalences.

    parse_schema_from_yaml_node defaults store_type to mutable_csr; DumpToYaml
    omits it, emits the default empty graph id/description and vertex
    descriptions. No type/property/key/edge/storage-contract fields are erased.
    The independent binary schema comparison only allows map-entry reordering.
    """
    value = json.loads(json.dumps(value))
    require(isinstance(value, dict), 'Unknown graph YAML schema shape')
    if 'store_type' in value:
        require(value['store_type'] == 'mutable_csr', 'Unsupported graph store_type default')
        del value['store_type']
    for name in ('id', 'description'):
        if value.get(name) == '':
            del value[name]
    for vertex in value.get('schema', {}).get('vertex_types', []):
        if isinstance(vertex, dict) and vertex.get('description') == '':
            del vertex['description']
    return value


def checkpoint_column_type(value):
    """The concrete TypedColumn layouts; variable/unknown types fail closed."""
    primitive = {
        'DT_BOOL': ('bool', 1), 'DT_SIGNED_INT32': ('int32', 4),
        'DT_SIGNED_INT64': ('int64', 8), 'DT_UNSIGNED_INT32': ('uint32', 4),
        'DT_UNSIGNED_INT64': ('uint64', 8), 'DT_FLOAT': ('float', 4),
        'DT_DOUBLE': ('double', 8),
    }
    if isinstance(value, dict) and set(value) == {'primitive_type'}:
        return primitive.get(value['primitive_type'])
    if value == {'temporal': {'date': ''}}:
        return ('date', 4)
    if value == {'temporal': {'datetime': ''}}:
        return ('datetime', 8)
    if isinstance(value, dict) and set(value) == {'string'}:
        inner = value['string']
        if isinstance(inner, dict) and set(inner) == {'var_char'}:
            spec = inner['var_char']
            if (isinstance(spec, dict) and set(spec) == {'max_length'}
                    and type(spec['max_length']) is int and 0 < spec['max_length'] <= 65535):
                return ('string', spec['max_length'])
    return None


def checkpoint_storage_layout(schema):
    """Resolve exact checkpoint names from schema, never by a suffix wildcard.

    Schema::parse_vertex_schema removes the one PK from the stored table.
    Table::initColumns uses the remaining property order. Unknown/legacy schema
    shapes have no additional supported changes, preserving the older checker.
    """
    columns, indexers, edges = {}, {}, {}
    raw = schema.get('schema', {})
    vertices = raw.get('vertex_types', [])
    if not all(isinstance(v, dict) for v in vertices):
        return columns, indexers, edges
    labels = {v.get('type_name') for v in vertices}
    require(len(labels) == len(vertices) and all(isinstance(x, str) and x for x in labels),
            'Unknown or duplicate storage vertex label')

    def properties(owner):
        props = owner.get('properties', [])
        require(isinstance(props, list) and all(isinstance(p, dict) for p in props),
                'Unknown storage property list')
        require([p.get('property_id') for p in props] == list(range(len(props)))
                and len({p.get('property_name') for p in props}) == len(props),
                'Unknown or duplicate physical property order')
        return props

    def add_columns(prefix, props, owner):
        for position, prop in enumerate(props):
            name = prefix + '.col_' + str(position)
            require(name not in columns, 'Ambiguous physical column filename')
            columns[name] = dict(owner=owner, property=prop['property_name'],
                layout=checkpoint_column_type(prop.get('property_type')))

    for vertex in vertices:
        label = vertex['type_name']
        require('/' not in label and label not in ('.', '..'), 'Unsafe storage label')
        props, keys = properties(vertex), vertex.get('primary_keys')
        require(isinstance(keys, list) and len(keys) == 1
                and sum(p['property_name'] == keys[0] for p in props) == 1,
                'Unsupported checkpoint primary key declaration')
        primary = next(p for p in props if p['property_name'] == keys[0])
        indexers['checkpoint/indexer_vertex_map_' + label] = dict(
            label=label, property=keys[0], layout=checkpoint_column_type(primary['property_type']))
        add_columns('checkpoint/vertex_table_' + label,
                    [p for p in props if p['property_name'] != keys[0]], dict(kind='vertex', label=label))
    for edge in raw.get('edge_types', []):
        require(isinstance(edge, dict), 'Unknown storage edge declaration')
        props = properties(edge)
        label = edge.get('type_name')
        require(isinstance(label, str) and label and '/' not in label, 'Unsafe storage edge label')
        for pair in edge.get('vertex_type_pair_relations', []):
            src, dst = pair.get('source_vertex'), pair.get('destination_vertex')
            require(src in labels and dst in labels, 'Unknown storage edge endpoint')
            stem = src + '_' + label + '_' + dst
            prefix, statistic = 'checkpoint/e_' + stem + '_data', 'checkpoint/statistics_' + stem
            require(statistic not in edges, 'Ambiguous physical edge filename')
            owner = dict(kind='edge', source=src, edge=label, destination=dst, statistics=statistic)
            edges[statistic] = dict(owner=owner, prefix=prefix, columns=len(props))
            add_columns(prefix, props, owner)
    return columns, indexers, edges


def _verified_small_bytes(database, name, identity, maximum=1 << 20):
    record = identity['files'].get(name)
    require(record is not None and record['size'] <= maximum, 'Missing/oversized checkpoint metadata: ' + name)
    payload = (Path(database) / name).read_bytes()
    require(len(payload) == record['size'] and hashlib.sha256(payload).hexdigest() == record['sha256'],
            'Checkpoint metadata differs from captured identity: ' + name)
    return payload


def _prefix_preserved(before, after, database, name):
    old, new = before['files'].get(name), after['files'].get(name)
    require(old is not None and new is not None and new['size'] >= old['size'],
            'Checkpoint capacity shrank or lost a file: ' + name)
    require(old == new or sha(Path(database) / name, old['size']) == old['sha256'],
            'Existing graph data bytes changed: ' + name)


def checkpoint_string_values_preserved(before, after, database, source_database, prefix, layout):
    """Prove every original string slot, including unused capacity, unchanged.

    mmap_array<string_view>::compact may relocate item offsets (including the
    offsets of empty strings) while preserving get(i). Compare the exact bytes
    addressed by each original slot, never a multiset of strings. Both complete
    identities must have been captured from the same closed, stat-stable files
    by the caller. No logical string value, length, append position or old slot
    is ignored; newly allocated slots must decode to the empty string.
    """
    require(source_database is not None, 'Original source required for string value proof')
    names = [prefix + suffix for suffix in ('.items', '.data', '.pos')]
    require(all(name in identity['files'] for identity in (before, after) for name in names),
            'Incomplete string checkpoint files: ' + prefix)
    item_name, data_name, pos_name = names
    old_items, new_items = (identity['files'][item_name]['size'] for identity in (before, after))
    old_data, new_data = (identity['files'][data_name]['size'] for identity in (before, after))
    require(old_items % 8 == new_items % 8 == 0 and new_items >= old_items and new_data >= old_data,
            'Invalid string capacity extension: ' + prefix)
    old_pos = _verified_small_bytes(source_database, pos_name, before)
    new_pos = _verified_small_bytes(database, pos_name, after)
    require(len(old_pos) == len(new_pos) == 8 and old_pos == new_pos, 'String append position changed')
    require(struct.unpack('<Q', old_pos)[0] <= old_data, 'Invalid string append position')
    old_rows, new_rows = old_items // 8, new_items // 8
    digest = hashlib.sha256()
    relocated = nonempty_relocated = empty = 0
    with ExitStack() as stack:
        streams = {}
        original_stats = {}
        for side, root, identity in (('old', source_database, before), ('new', database, after)):
            for name in (item_name, data_name):
                stream = stack.enter_context((Path(root) / name).open('rb'))
                stat = os.fstat(stream.fileno())
                require(stat.st_size == identity['files'][name]['size'],
                        'String checkpoint differs from captured size: ' + name)
                streams[side, name] = stream
                original_stats[side, name] = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)
        data = {}
        for side, size in (('old', old_data), ('new', new_data)):
            data[side] = stack.enter_context(mmap.mmap(streams[side, data_name].fileno(), 0,
                access=mmap.ACCESS_READ)) if size else b''

        def decode(item, extent, original):
            offset, length = item & ((1 << 48) - 1), item >> 48
            require(offset <= extent and length <= extent - offset and length <= layout[1],
                    'String item outside its original data extent' if original else
                    'Normalized string item outside its data extent')
            return offset, length

        row = 0
        old_stream, new_stream = streams['old', item_name], streams['new', item_name]
        while row < old_rows:
            count = min(16384, old_rows - row)
            original_chunk, normalized_chunk = old_stream.read(count * 8), new_stream.read(count * 8)
            require(len(original_chunk) == len(normalized_chunk) == count * 8, 'Truncated string item')
            for (a,), (b,) in zip(struct.iter_unpack('<Q', original_chunk), struct.iter_unpack('<Q', normalized_chunk)):
                old_offset, old_length = decode(a, old_data, True)
                new_offset, new_length = decode(b, new_data, False)
                require(old_length == new_length, 'String length changed at slot ' + str(row) + ': ' + prefix)
                old_value = data['old'][old_offset:old_offset + old_length]
                new_value = data['new'][new_offset:new_offset + new_length]
                require(old_value == new_value, 'String value changed at slot ' + str(row) + ': ' + prefix)
                digest.update(struct.pack('<H', old_length))
                digest.update(old_value)
                if old_offset != new_offset:
                    relocated += 1
                    nonempty_relocated += int(old_length != 0)
                empty += int(old_length == 0)
                row += 1
        while row < new_rows:
            count = min(16384, new_rows - row)
            chunk = new_stream.read(count * 8)
            require(len(chunk) == count * 8, 'Truncated new string capacity')
            for (item,) in struct.iter_unpack('<Q', chunk):
                _, length = decode(item, new_data, False)
                require(length == 0, 'New string capacity contains a nonempty value: ' + prefix)
                row += 1
        for key, stream in streams.items():
            stat = os.fstat(stream.fileno())
            require((stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns) == original_stats[key],
                    'String checkpoint changed during value comparison: ' + prefix)
    return dict(original_slots=old_rows, normalized_slots=new_rows,
        all_original_slot_values_equal=True, slot_order_preserved=True,
        value_sequence_sha256=digest.hexdigest(), relocated_slots=relocated,
        relocated_nonempty_slots=nonempty_relocated, original_empty_slots=empty,
        new_slots_empty=True, append_position_unchanged=True,
        raw_offset_identity_required=False, unreachable_data_bytes_are_not_string_values=True)


def _prime_moduli():
    """Read the exact audited C++ table, checking each selected function body."""
    path = Path(__file__).resolve().parents[1] / 'third_party/flat_hash_map/flat_hash_map.hpp'
    text = path.read_text()
    found = re.search(r'void set_mod_function_by_index\(size_t index\)\s*\{.*?'
                      r'mod_functions\[\]\)\(size_t\)\s*=\s*\{(.*?)\};', text, re.S)
    require(found is not None, 'Unknown indexer prime policy format')
    names = [x.strip() for x in found.group(1).split(',') if x.strip()]
    require(all(re.fullmatch(r'&mod[0-9]+', x) for x in names), 'Unknown indexer modulus entry')
    values = [int(x[4:]) for x in names]
    require(len(set(values)) == len(values) and values[0] == 0, 'Invalid indexer modulus table')
    for modulus in values[1:]:
        require(re.search(r'static size_t mod' + str(modulus) + r'\(size_t hash\)\s*\{\s*'
                          r'return hash % ' + str(modulus) + r'llu;\s*\}', text) is not None,
                'Unknown indexer modulus implementation')
    return values


def _indexer_hash(value, kind):
    mask = (1 << 64) - 1
    value &= mask
    if kind == 'int64':
        value = ((value ^ (value >> 30)) * 0xbf58476d1ce4e5b9) & mask
        value = ((value ^ (value >> 27)) * 0x94d049bb133111eb) & mask
        value ^= value >> 31
    return value


def checkpoint_indexer_identity(database, prefix, layout, identity):
    """Validate LFIndexer<uint32_t> linear probing and every OID -> VID.

    This proves the map itself, including absent/tombstoned IDs. Merely having
    the same occupied-slot count or sorted keys cannot prove lookup behavior.
    Only the four integer PK types with known GHash/std::hash ABI are supported.
    """
    require(sys.byteorder == 'little' and struct.calcsize('P') == 8,
            'Unsupported indexer checkpoint ABI')
    types = {'int32': (13, 'i'), 'int64': (14, 'q'), 'uint32': (30, 'I'), 'uint64': (31, 'Q')}
    require(layout and layout[0] in types, 'Unsupported rehashed primary key type')
    payload = _verified_small_bytes(database, prefix + '.meta', identity)
    require(len(payload) == 28, 'Unknown LFIndexer metadata layout')
    kind, count, last_slot, policy = struct.unpack('<iQQQ', payload)
    moduli = _prime_moduli()
    require(kind == types[layout[0]][0] and 0 < policy < len(moduli)
            and last_slot + 1 == moduli[policy], 'Indexer key type/modulus metadata differs')
    slot_count = last_slot + 1
    require(identity['files'][prefix + '.indices']['size'] == 4 * slot_count
            and count < slot_count and count < 0xFFFFFFFF,
            'Indexer capacity or termination sentinel is invalid')
    key_size = identity['files'][prefix + '.keys']['size']
    require(key_size % layout[1] == 0 and key_size // layout[1] >= count,
            'Indexer key capacity is invalid')
    indices = array('I')
    path = Path(database) / (prefix + '.indices')
    require(sha(path) == identity['files'][prefix + '.indices']['sha256'], 'Indexer slots changed since capture')
    with path.open('rb') as stream:
        indices.fromfile(stream, slot_count)
    with (Path(database) / (prefix + '.keys')).open('rb') as stream:
        key_bytes = stream.read(count * layout[1])
    require(len(key_bytes) == count * layout[1], 'Truncated indexer key sequence')
    keys = [x[0] for x in struct.iter_unpack('<' + types[layout[0]][1], key_bytes)]
    occupied = bytearray(count)
    for vid in indices:
        if vid != 0xFFFFFFFF:
            require(vid < count and not occupied[vid], 'Invalid or duplicate indexed VID')
            occupied[vid] = 1
    digest, mapped_count = hashlib.sha256(), 0
    for vid, present in enumerate(occupied):
        if not present:
            continue
        slot = _indexer_hash(keys[vid], layout[0]) % slot_count
        steps = 0
        while indices[slot] != 0xFFFFFFFF and keys[indices[slot]] != keys[vid]:
            slot = (slot + 1) % slot_count
            steps += 1
            require(steps < slot_count, 'Indexer lookup does not terminate')
        require(indices[slot] == vid, 'Indexer lookup returns a different/missing VID')
        digest.update(struct.pack('<I', vid))
        digest.update(key_bytes[vid * layout[1]:(vid + 1) * layout[1]])
        mapped_count += 1
    return dict(format='little_endian_size64_vid32_LFIndexer_integer_v1', type=layout[0],
        declared_rows=count, mapped_count=mapped_count, mapping_sha256=digest.hexdigest(),
        allocated_key_slots=key_size // layout[1], hash_slots=slot_count, modulus_index=policy)


def checkpoint_capacity_changes(before, after, database, source_database=None):
    """Additional *proved* layout changes; all other files remain byte exact."""
    columns, indexers, edge_tables = checkpoint_storage_layout(before['schema'])
    accepted, details = {}, []
    changed = {name for name in before['files'] if before['files'][name] != after['files'][name]}

    def accept(name, mode, detail):
        require(name not in accepted, 'Ambiguous checkpoint change proof: ' + name)
        accepted[name] = mode
        details.append(dict(kind='capacity_contract', path=name, **detail))

    for prefix, column in columns.items():
        names = [prefix] if column['layout'] and column['layout'][0] != 'string' else [
            prefix + suffix for suffix in ('.items', '.data', '.pos')]
        if not changed.intersection(names):
            continue
        layout, owner = column['layout'], column['owner']
        require(layout is not None, 'Unsupported changed property column type: ' + prefix)
        fixed = layout[0] != 'string'
        item_path, width = (prefix, layout[1]) if fixed else (prefix + '.items', 8)
        require(item_path in before['files'] and item_path in after['files'], 'Missing property column: ' + prefix)
        old_size, new_size = before['files'][item_path]['size'], after['files'][item_path]['size']
        require(old_size % width == new_size % width == 0, 'Misaligned property column capacity: ' + prefix)
        old_rows, new_rows = old_size // width, new_size // width
        require(new_rows >= old_rows, 'Property column capacity shrank: ' + prefix)
        if owner['kind'] == 'vertex':
            highest = before['trackers'][owner['label']]['highest_live_vid']
            require(highest is None or highest < old_rows, 'Live VID lies outside original property column')
        else:
            require(source_database is not None, 'Original source required for edge table capacity proof')
            stats = owner['statistics']
            a = _verified_small_bytes(source_database, stats, before)
            b = _verified_small_bytes(database, stats, after)
            require(len(a) == len(b) == 16, 'Unknown edge statistics layout')
            old_capacity, old_count = struct.unpack('<QQ', a)
            new_capacity, new_count = struct.unpack('<QQ', b)
            require(old_count == new_count <= old_capacity <= new_capacity
                    and (old_capacity, new_capacity) == (old_rows, new_rows),
                    'Edge property row count/capacity changed inconsistently')
        if fixed:
            for name in names:
                _prefix_preserved(before, after, database, name)
            mode = 'typed_property_capacity_append_preserving_all_original_bytes'
            proof = dict(original_slots=old_rows, normalized_slots=new_rows, original_bytes_preserved=True)
        else:
            proof = checkpoint_string_values_preserved(before, after, database, source_database, prefix, layout)
            mode = 'verified_string_slots_equal_after_capacity_or_offset_normalization'
        proof.update(property=column['property'], owner=owner, layout=list(layout),
            newly_allocated_slots_are_outside_original_visible_domain=True)
        for name in names:
            if name in changed:
                accept(name, mode, proof)

    for name, edge in edge_tables.items():
        if name not in changed:
            continue
        require(source_database is not None, 'Original source required for edge statistics proof')
        old = _verified_small_bytes(source_database, name, before)
        new = _verified_small_bytes(database, name, after)
        require(len(old) == len(new) == 16, 'Unknown edge statistics layout')
        oc, rows = struct.unpack('<QQ', old)
        nc, new_rows = struct.unpack('<QQ', new)
        require(rows == new_rows <= oc <= nc and edge['columns'] > 0, 'Edge property row count changed')
        for i in range(edge['columns']):
            col = edge['prefix'] + '.col_' + str(i)
            layout = columns[col]['layout']
            require(layout is not None, 'Unsupported edge statistics column type')
            file, width = (col + '.items', 8) if layout[0] == 'string' else (col, layout[1])
            require(before['files'][file]['size'] == oc * width
                    and after['files'][file]['size'] == nc * width,
                    'Edge statistics and property column capacity differ')
        accept(name, 'edge_property_capacity_only_with_unchanged_row_count',
               dict(owner=edge['owner'], original_capacity=oc, normalized_capacity=nc, row_count=rows))

    for prefix, indexer in indexers.items():
        names = {prefix + suffix for suffix in ('.meta', '.indices')}
        if not changed.intersection(names):
            continue
        require(source_database is not None, 'Original source required for rehashed indexer proof')
        _prefix_preserved(before, after, database, prefix + '.keys')
        old = checkpoint_indexer_identity(source_database, prefix, indexer['layout'], before)
        new = checkpoint_indexer_identity(database, prefix, indexer['layout'], after)
        require(all(old[key] == new[key] for key in ('format', 'type', 'declared_rows',
                    'mapped_count', 'mapping_sha256')) and new['allocated_key_slots'] >= old['allocated_key_slots'],
                'Primary key to VID mapping changed')
        for name in names & changed:
            accept(name, 'verified_LFIndexer_rehash_with_identical_primary_key_to_VID_mapping',
                   dict(label=indexer['label'], original=old, normalized=new))
    return accepted, details


def compare_graph_identity(before, after, database, source_database=None):
    require(checkpoint_schema_identity(before['schema']) == checkpoint_schema_identity(after['schema']),
            'Logical graph schema changed')
    require(set(before['files']) == set(after['files']), 'Graph file identity set changed')
    require(set(before['trackers']) == set(after['trackers']), 'Vertex label set changed')
    comparisons = []
    tracker_names = set()
    for label, old in before['trackers'].items():
        new = after['trackers'][label]
        require(all(old[key] == new[key] for key in
            ('format', 'live_count', 'highest_live_vid', 'visible_vid_sequence_sha256')),
            'Visible VID sequence changed: ' + label)
        tracker_names.update('checkpoint/vertex_tracker_' + label + suffix for suffix in ('.meta', '.ts'))
        comparisons.append(dict(kind='vertex_visibility', label=label, before=old, after=new,
            rationale='Only live timestamps/capacity may normalize; exact sorted valid VID sequence is unchanged'))
    capacity_changes, capacity_details = checkpoint_capacity_changes(before, after, database, source_database)
    comparisons.extend(capacity_details)
    for name, old in before['files'].items():
        new = after['files'][name]
        if old == new:
            mode = 'byte_identical'
        elif name in tracker_names:
            mode = 'verified_vertex_visibility_format'
        elif name == 'graph.yaml':
            mode = 'schema_identical_after_proven_checkpoint_default_serialization'
        elif name == 'schema':
            require(before['binary_schema']['canonical_sha256'] == after['binary_schema']['canonical_sha256'],
                    'Binary schema changed beyond unordered edge-schema entry order')
            mode = 'identical_binary_schema_with_only_unordered_edge_map_reordering'
        elif name in capacity_changes:
            mode = capacity_changes[name]
        elif (name.startswith('checkpoint/') and Path(name).suffix in APPENDABLE_SUFFIXES
              and new['size'] >= old['size']):
            require(sha(Path(database) / name, old['size']) == old['sha256'],
                    'Existing graph data bytes changed: ' + name)
            mode = 'capacity_append_preserving_all_original_bytes'
        else:
            raise ValueError('Unsupported graph serialization change: ' + name)
        comparisons.append(dict(kind='file', path=name, comparison=mode, before=old, after=new))
    return comparisons


def require_no_measurements(root):
    root = Path(root)
    forbidden = [root / name for name in ('measurement-complete.json', 'results.json', 'results.csv')]
    forbidden += [root / 'baseline' / name for name in ('validated.json', 'database-snapshot.json')]
    forbidden += list((root / 'baseline').glob('batch-*'))
    forbidden += list((root / 'configurations').glob('*/measurements'))
    require(not any(path.exists() for path in forbidden),
            'Cannot normalize after workload measurements or their checkpoints exist')


def require_baseline_layout(database, measurement_root):
    root = Path(measurement_root).resolve()
    require(Path(database).resolve() == (root / 'baseline/database').resolve(),
            'Database must be the measurement root baseline/database')
    require_no_measurements(root)


def run_tool(binary, request, folder, stem, timeout):
    folder.mkdir(parents=True, exist_ok=True)
    ip, op = folder / (stem + '-input.json'), folder / (stem + '-output.json')
    atomic_json(ip, request)
    with (folder / (stem + '.log')).open('x') as log:
        process = subprocess.run([str(binary), str(ip), str(op)], stdout=log, stderr=subprocess.STDOUT,
                                 timeout=timeout, check=False)
    require(process.returncode == 0 and op.is_file(), 'Normalization inspection failed: ' + stem)
    result = read(op)
    require(result.get('complete') is True, 'Incomplete normalization inspection: ' + stem)
    return result


def inspect_database(database, engine, folder, timeout, statistics_collection_limits=None):
    """No workload execution: empty-query source statistics and constant planning."""
    folder.mkdir(parents=True, exist_ok=True)
    schema_path, stats_path = folder / 'schema.yaml', folder / 'statistics.json'
    exported = run_tool(engine / 'estimate_index_queries', dict(database_path=str(database), queries=[],
        schema_output=str(schema_path), stats_output=str(stats_path),
        statistics_collection_limits=canonical_limits(statistics_collection_limits) or {}),
        folder, 'source-statistics', timeout)
    require(exported.get('source_statistics_only') is True and exported.get('queries') == []
            and exported.get('registered_catalog_entries') == [], 'Source export used queries or hypothetical FILLs')
    captured = run_tool(engine / 'benchmark_index_queries', dict(database=str(database),
        prepare_only=True, commands=[], queries=[dict(id='normalization:no-ready-index', cypher='RETURN 1')],
        runs=1, warmup=0, **job_fields(statistics_collection_limits)), folder, 'catalog-check', timeout)
    require(captured.get('prepare_only') is True and captured.get('executes_queries') is False,
            'Catalog check executed a query')
    rows = captured.get('queries', [])
    require(len(rows) == 1 and rows[0].get('id') == 'normalization:no-ready-index'
            and rows[0].get('ok') is True and rows[0].get('plan_capture_ok') is True
            and rows[0].get('plan_source') == 'opened_database_catalog'
            and rows[0].get('ready_fill_indexes') == [] and rows[0].get('samples') == [],
            'Baseline catalog contains READY FILLs or lacks read-only catalog evidence')
    statistics = read(stats_path)
    limits = canonical_limits(statistics_collection_limits)
    if limits is not None:
        require(statistics['degree_statistics']['collection_budget'] == limits and
                captured.get('statistics_collection_limits') == limits,
                'Normalization tools did not use the requested common statistics budget')
    return dict(schema=yaml.safe_load(schema_path.read_text()), statistics=statistics,
                ready_fill_indexes=[], workload_query_samples=0)


def implementation_files():
    repo = Path(__file__).resolve().parents[1]
    return [Path(__file__), repo / 'myscripts/measure_index_runtime.py',
        repo / 'selection/hetionet_rewrite_rerun.py', repo / 'selection/hetionet_implicit_campaign.py',
        repo / 'selection/tests/test_normalize_owned_baseline.py',
        repo / 'selection/runtime_statistics_policy.py',
        repo / 'myscripts/statistics_collection_options.py',
        *[repo / rel for rel in CPP_CONTRACT]]


def expected_published_marker(original, completed_path, completion):
    return {**original, 'clone_snapshot': completion['normalized_snapshot'],
        'normalization': dict(format_version=VERSION, evidence=str(completed_path),
            evidence_sha256=sha(completed_path), original_marker_sha256=completion['original_marker_sha256'],
            snapshot_kind='owned_source_clone_after_verified_index_free_checkpoint')}


def verify_published_normalization(source, database, expected_source_snapshot, evidence, *, engine, measurement_root, statistics_collection_limits=None):
    """Read-only verification; never accepts an unpublished/failed half attempt."""
    source, database, evidence, engine = map(lambda x: Path(x).resolve(), (source, database, evidence, engine))
    require_baseline_layout(database, measurement_root)
    complete_path = evidence / 'normalization-complete.json'
    require(complete_path.is_file() and not (evidence / 'failure.json').exists(),
            'Normalization attempt is incomplete; no automatic acceptance or re-execution')
    complete = read(complete_path)
    require(complete['status'] == 'verified_index_free_normalization' and complete['format_version'] == VERSION,
            'Unknown normalization evidence format')
    require(complete['source'] == str(source) and complete['database'] == str(database)
            and complete['source_snapshot'] == expected_source_snapshot and complete['engine'] == str(engine),
            'Normalization provenance changed')
    require_snapshot(source, expected_source_snapshot)
    require_snapshot(database, complete['normalized_snapshot'])
    for path, digest in complete['evidence_sha256'].items():
        require(sha(path) == digest, 'Normalization evidence changed: ' + path)
    manifest = read(evidence / 'normalization-manifest.json')
    require(manifest.get('statistics_collection_limits') == canonical_limits(statistics_collection_limits),
            'Normalization statistics collection policy changed')
    for group in ('implementation_sha256', 'engine_files_sha256'):
        for path, digest in manifest[group].items():
            require(sha(path) == digest, 'Normalization implementation or engine changed: ' + path)
    original = read(evidence / 'original-clone-complete.json')
    require(graph_identity(database) == read(evidence / 'graph-identity-after.json'),
            'Normalized graph content changed since publication')
    require(graph_identity(source) == read(evidence / 'graph-identity-before.json'),
            'Original source graph content changed since publication')
    marker = read(database.parent / 'clone-complete.json')
    require(marker == expected_published_marker(original, complete_path, complete),
            'Missing or altered normalization marker publication')
    return complete


@contextmanager
def publication_lock(database):
    path = Path(database).parent / '.baseline-normalization.lock'
    with path.open('a') as stream:
        try:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError('Another normalization process owns this baseline') from error
        yield


def normalize_baseline(source, database, expected_source_snapshot, evidence, *, engine, measurement_root, timeout=1800, statistics_collection_limits=None):
    source, database, evidence, engine = map(lambda x: Path(x).resolve(), (source, database, evidence, engine))
    statistics_collection_limits = canonical_limits(statistics_collection_limits)
    require(source != database and source not in database.parents and database not in source.parents,
            'Normalization needs an independent owned clone')
    require(database not in evidence.parents and evidence != database, 'Evidence must be outside graph directory')
    require(database.is_dir() and (database / '.index-runtime-sandbox').is_file(), 'Missing owned clone marker')
    require(not isinstance(timeout, bool) and isinstance(timeout, int) and timeout > 0, 'Invalid normalization timeout')
    ownership = read(database / '.index-runtime-sandbox')
    require(Path(ownership['source']).resolve() == source, 'Owned clone has a different source')
    require_baseline_layout(database, measurement_root)
    os.environ['LD_LIBRARY_PATH'] = str(engine)
    guards = [EngineGuard(engine / name) for name in ('benchmark_index_queries', 'estimate_index_queries')]
    require(all(engine / 'libneug.so' in guard.paths for guard in guards), 'Tools did not load the requested frozen engine')
    with publication_lock(database):
        if evidence.exists():
            return verify_published_normalization(source, database, expected_source_snapshot, evidence,
                engine=engine, measurement_root=measurement_root,
                statistics_collection_limits=statistics_collection_limits)
        marker_path = database.parent / 'clone-complete.json'
        original_bytes = marker_path.read_bytes()
        original = json.loads(original_bytes)
        require('normalization' not in original, 'Another normalization marker already exists')
        require(original['source'] == str(source) and original['source_snapshot'] == expected_source_snapshot,
                'Original clone provenance changed')
        require_snapshot(source, expected_source_snapshot)
        require_snapshot(database, original['clone_snapshot'])
        evidence.mkdir(parents=True)
        original_path = evidence / 'original-clone-complete.json'
        original_path.write_bytes(original_bytes)
        manifest = dict(format_version=VERSION, source=str(source), database=str(database), engine=str(engine),
            source_snapshot=expected_source_snapshot, original_marker_sha256=sha(original_path),
            **job_fields(statistics_collection_limits),
            commands=['RETURN 1'], workload_query_execution=False, candidate_builds=0,
            normalization_is_separate_from_existing_experiment_manifest=True,
            implementation_sha256={str(p.resolve()): sha(p) for p in implementation_files()},
            engine_files_sha256={str(p): sha(p) for guard in guards for p in guard.paths},
            engine_guard_digests=[guard.digest for guard in guards],
            visibility_contract='Closed committed checkpoint: uint32 VID and timestamps; only 0 live, UINT32_MAX deleted, other timestamps refused; exact ordered valid VID sequence and per-label source counts preserved')
        atomic_json(evidence / 'normalization-manifest.json', manifest)
        start = time.monotonic()
        try:
            before_identity = graph_identity(database)
            source_identity = graph_identity(source)
            require(before_identity == source_identity, 'Owned clone graph bytes differ from the original source')
            atomic_json(evidence / 'graph-identity-before.json', before_identity)
            before_allocations = settled_allocation_snapshot(database)
            atomic_json(evidence / 'allocation-before.json', before_allocations)
            before_inspection = inspect_database(database, engine, evidence / 'before', timeout,
                **job_fields(statistics_collection_limits))
            atomic_json(evidence / 'vertex-visibility-before.json',
                        verify_vertex_visibility(before_identity, before_inspection))
            require_snapshot(database, original['clone_snapshot'])
            atomic_json(evidence / 'inspection-before.json', before_inspection)
            normalized = normalize_owned_clone(engine / 'benchmark_index_queries', database, evidence,
                guard=guards[0], timeout=timeout, **job_fields(statistics_collection_limits))
            request = read(evidence / 'baseline-normalization-input.json')
            output = read(evidence / 'baseline-normalization-output.json')
            require(request['database'] == str(database) and request['commands'] == ['RETURN 1']
                    and request['queries'] == [] and request['runs'] == 1 and request['warmup'] == 0
                    and request.get('statistics_collection_limits') == statistics_collection_limits,
                    'Normalization executed unexpected commands or samples')
            require(output.get('complete') is True and output.get('queries') == [],
                    'Normalization command failed or returned workload samples')
            after_snapshot = database_snapshot(database)
            after_inspection = inspect_database(database, engine, evidence / 'after', timeout,
                **job_fields(statistics_collection_limits))
            require_snapshot(database, after_snapshot)
            require(before_inspection == after_inspection, 'Base source statistics or schema changed')
            after_identity = graph_identity(database)
            atomic_json(evidence / 'vertex-visibility-after.json',
                        verify_vertex_visibility(after_identity, after_inspection))
            identity_checks = compare_graph_identity(before_identity, after_identity, database, source)
            after_allocations = settled_allocation_snapshot(database)
            require(normalized['source_allocated_bytes'] == sum(before_allocations.values())
                    and normalized['normalized_baseline_allocated_bytes'] == sum(after_allocations.values())
                    and normalized['normalization_growth'] == allocation_growth(before_allocations, after_allocations),
                    'Recorded allocation evidence differs')
            atomic_json(evidence / 'inspection-after.json', after_inspection)
            atomic_json(evidence / 'graph-identity-after.json', after_identity)
            atomic_json(evidence / 'graph-identity-comparison.json', identity_checks)
            atomic_json(evidence / 'allocation-after.json', after_allocations)
            require_snapshot(source, expected_source_snapshot)
            require(graph_identity(source) == source_identity, 'Original source graph content changed')
            for guard in guards:
                guard.verify(full=True)
            require(marker_path.read_bytes() == original_bytes, 'Clone marker changed concurrently')
            files = sorted(path for path in evidence.rglob('*') if path.is_file())
            completion = dict(status='verified_index_free_normalization', format_version=VERSION,
                source=str(source), database=str(database), engine=str(engine), source_snapshot=expected_source_snapshot,
                original_clone_snapshot=original['clone_snapshot'], normalized_snapshot=after_snapshot,
                original_marker_sha256=sha(original_path), source_snapshot_unchanged=True,
                logical_graph_identity_unchanged=True, schema_and_source_statistics_unchanged=True,
                ready_fill_indexes_before=0, ready_fill_indexes_after=0, workload_query_samples=0,
                workload_queries_executed=0, metadata_constant_plans=2, physical_index_builds=0,
                index_storage_bytes=0, normalization_growth_bytes=normalized['normalization_growth']['allocated_file_growth_bytes'],
                elapsed_seconds=time.monotonic()-start, evidence_sha256={str(p):sha(p) for p in files})
            complete_path = evidence / 'normalization-complete.json'
            atomic_json(complete_path, completion)
            atomic_json(marker_path, expected_published_marker(original, complete_path, completion))
            return completion
        except BaseException as error:
            atomic_json(evidence / 'failure.json', dict(status='failed_without_publishing_normalized_marker',
                error=repr(error), elapsed_seconds=time.monotonic()-start,
                original_marker_unchanged=marker_path.read_bytes() == original_bytes,
                no_automatic_partial_recovery=True))
            raise


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-config', type=Path, required=True,
                        help='Immutable JSON with database and database_snapshot fields')
    parser.add_argument('--database', type=Path, required=True)
    parser.add_argument('--engine', type=Path, required=True)
    parser.add_argument('--evidence', type=Path, required=True)
    parser.add_argument('--measurement-root', type=Path, required=True)
    parser.add_argument('--timeout', type=int, default=1800)
    parser.add_argument('--statistics-source', type=Path,
                        help='Frozen input root; use its prepare/statistics.json collection budget')
    args = parser.parse_args(argv)
    config = read(args.source_config)
    policy = source_policy(args.statistics_source) if args.statistics_source else None
    limits = verify_policy(policy) if policy else None
    result = normalize_baseline(Path(config['database']), args.database, config['database_snapshot'],
        args.evidence, engine=args.engine, measurement_root=args.measurement_root, timeout=args.timeout,
        statistics_collection_limits=limits)
    print(json.dumps({key:result[key] for key in ('status','normalization_growth_bytes','elapsed_seconds',
        'workload_query_samples','physical_index_builds','logical_graph_identity_unchanged')}, sort_keys=True))


if __name__ == '__main__':
    main()
