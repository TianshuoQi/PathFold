"""Observe catalog and storage behavior across a FILL index drop."""

import json
import os
from pathlib import Path
import subprocess
import sys


root, engine = map(lambda path: Path(path).resolve(), sys.argv[1:])
root.mkdir(parents=True)
database = root / 'database'
database.mkdir()
(database / '.index-runtime-sandbox').touch()
runner = engine / 'benchmark_index_queries'


def run(name, queries=(), commands=()):
    ip, op = [root / f'{name}-{suffix}.json' for suffix in ('input', 'output')]
    input_queries = [dict(id=str(i), cypher=query, export_rows=True) for i, query in enumerate(queries)]
    ip.write_text(json.dumps(dict(database=str(database), queries=input_queries, commands=list(commands),
                                  runs=1, warmup=0)))
    env = {**os.environ, 'LD_LIBRARY_PATH': str(engine), 'NEUG_DISABLE_INDEX_REWRITE': '1'}
    with (root / f'{name}.log').open('w') as log:
        result = subprocess.run(['taskset', '-c', str(min(os.sched_getaffinity(0))), str(runner), str(ip), str(op)],
                                env=env, stdout=log, stderr=log, timeout=60)
    payload = json.loads(op.read_text()) if op.exists() else {}
    return result.returncode, payload


def files():
    return {str(path.relative_to(database)): [path.stat().st_size, path.stat().st_blocks * 512]
            for path in database.rglob('*') if path.is_file() and path.name != 'neugdb.lock'}


base = ['CREATE NODE TABLE A(id INT64 PRIMARY KEY)',
        'CREATE NODE TABLE B(id INT64 PRIMARY KEY)',
        'CREATE NODE TABLE C(id INT64 PRIMARY KEY)',
        'CREATE REL TABLE AB(FROM A TO B)',
        'CREATE REL TABLE BC(FROM B TO C)',
        'CREATE (a:A {id:1}), (b:B {id:2}), (c:C {id:3}), (a)-[:AB]->(b), (b)-[:BC]->(c)']
node_ddl = 'ALTER TABLE A ADD iv_b_count INT64'
node_fill = ('FILL A(iv_b_count) FROM (MATCH (a:A)-[:AB]->(b:B) '
             'RETURN a.id, count(*) AS iv_b_count)')
edge_ddl = 'CREATE REL TABLE IVF_TEST(FROM C TO A)'
edge_fill = 'FILL IVF_TEST() FROM (MATCH (a:A)-[:AB]->(:B)-[:BC]->(c:C) RETURN c, a)'
catalog = 'CALL show_indexes() RETURN *'
node_read = 'MATCH (a:A) RETURN a.iv_b_count AS materializedCount'
edge_read = 'MATCH ()-[:IVF_TEST]->() RETURN count(*) AS materializedCount'

assert run('base', commands=base)[0] == 0
base_files = files()
assert run('build', commands=(node_ddl, node_fill, edge_ddl, edge_fill))[0] == 0
build_files = files()
status, before = run('before', (catalog, node_read, edge_read))
assert status == 0
index_rows = before['queries'][0]['rows']
assert len(index_rows) == 2 and {row[0] for row in index_rows} == {'A', 'IVF_TEST'}
assert all(row['rows'] == [[1]] for row in before['queries'][1:])
drop = [f"CALL drop_index('{table}','{index}') RETURN *" for table, index, *_ in index_rows]
assert run('drop', commands=drop)[0] == 0
drop_files = files()
status, after = run('after_drop', (catalog, node_read, edge_read))
assert after['queries'][0]['rows'] == []
node_remains = after['queries'][1].get('rows') == [[1]]
edge_remains = after['queries'][2].get('rows') == [[1]]

assert run('drop_storage', commands=('ALTER TABLE A DROP iv_b_count', 'DROP TABLE IVF_TEST'))[0] == 0
clean_files = files()
status, clean = run('after_storage_removal', (catalog,))
assert status == 0 and not clean['queries'][0]['rows']
for name, query in (('node_removed', node_read), ('edge_removed', edge_read)):
    _, absent = run(name, (query,))
    assert not absent['queries'][0]['ok']
assert run('refill', commands=(node_ddl, node_fill, edge_ddl, edge_fill))[0] == 0
status, refill = run('after_refill', (catalog, node_read, edge_read))
assert status == 0 and all(row['rows'] == [[1]] for row in refill['queries'][1:])
summary = dict(status='passed', registered_indexes_disappear_after_drop=True,
               materialized_node_column_remains_after_drop_index=node_remains,
               materialized_edge_table_remains_after_drop_index=edge_remains,
               explicit_ddl_removes_both=True,
               same_names_can_be_registered_again=True,
               allocations={name: sum(row[1] for row in snapshot.values()) for name, snapshot in
                (('base', base_files), ('built', build_files), ('drop_index', drop_files), ('drop_storage', clean_files))},
               remaining_added_files_after_explicit_cleanup=sorted(set(clean_files) - set(base_files)))
(root / 'summary.json').write_text(json.dumps(summary, indent=2) + '\n')
print(json.dumps(summary))
