"""Validate compact native counts on isolated copies of the frozen SF1 data."""
import argparse
import json
from pathlib import Path

import yaml

from .history import read, save, sha
from .ldbc_embedding_execution import signature
from myscripts import measure_index_runtime as runtime
from myscripts.index_native_materialization import native_realizations
from myscripts.index_native_presence import presence_condition
from myscripts.rewrite_index_query import ident, query_stages, fresh_name, tokens, decode
from myscripts.validate_manual_candidate_values import export_query


def source_and_read(candidate, access):
    sql = candidate['source_query'].strip().rstrip(';')
    stage = query_stages(sql)[-1]
    reserved = {decode(t['text']) for t in tokens(sql)}
    names = [fresh_name('__presence_export_' + str(i), reserved) for i in range(len(stage['items']))]
    source = sql[:stage['projection']] + 'WITH ' + ('DISTINCT ' if stage['distinct'] else '') + ','.join(
        item['expression'] + ' AS ' + ident(alias) for item, alias in zip(stage['items'], names))
    arity = len(candidate['keys'])
    nodes = {n['binding']: n for n in candidate['nodes']}
    patterns = ['(' + ident(alias) + ''.join(':' + ident(label) for label in nodes[key]['labels']) + ')'
                for alias, key in zip(names, candidate['keys'])]
    if access['native_kind'] == 'vertex':
        match, carrier = patterns[0], ident(names[0])
    else:
        carrier = ident(fresh_name('__presence_edge', reserved))
        match = patterns[0] + '-[' + carrier + ':' + '|'.join(map(ident, access['relationship_types'])) + ']->' + patterns[1]
    keys = []
    for i, name in enumerate(names[:arity]):
        keys.extend(['label(' + ident(name) + ') AS key_' + str(i) + '_label',
                     ident(name) + '.id AS key_' + str(i) + '_id'])
    projection = lambda values: ','.join(keys + [value + ' AS value_' + str(i) for i, value in enumerate(values)])
    return (source + ' RETURN ' + projection([ident(n) for n in names[arity:]]),
            'MATCH ' + match + ' WHERE ' + presence_condition(access, carrier) + ' RETURN ' +
            projection([carrier + '.' + ident(prop) for prop in access['value_properties']]))


def validate(previous, enumeration, output):
    previous, enumeration, output = map(lambda p: Path(p).resolve(), (previous, enumeration, output))
    if output.exists():
        raise ValueError('Use a new validation directory; attempts are never retried')
    output.mkdir(parents=True)
    session = read(previous/'session.json')
    old = previous.parent/'manual-embedding-verification/execution'
    prepared = read(old/'preparation.json')
    baseline, = [x for x in read(previous/'unique-policies.json') if not x['selected_count']]
    reference = previous/'measurements'/baseline['id']
    database = Path(read(reference/'deployment-adoption.json')['sandbox'])
    source_snapshot = runtime.snapshot(database)
    original_snapshot = runtime.snapshot(Path(session['database']))
    runner = Path('build/examples/cpp/benchmark_index_queries').resolve()
    guard = runtime.EngineGuard(runner)
    if guard.digest != session['engine_fingerprint']:
        raise ValueError('Original engine changed')
    schema = yaml.safe_load((Path(session['database'])/'graph.yaml').read_text())
    primary = {n['type_name']: n['primary_keys'][0] for n in schema['schema']['vertex_types']}
    logical = json.loads(enumeration.read_text())
    native, accesses, builds, rejected = native_realizations(logical, primary)
    if rejected:
        raise ValueError('A native realization was rejected')
    compact = [c for c in native['candidates'] if accesses[c['id']].get('presence_count_property')]
    report = {'status': 'running', 'validation_only': True, 'engine': guard.digest,
              'enumeration_sha256': sha(enumeration), 'candidate_values': [], 'isolated': {}}
    save(output/'builds.json', {c['id']: builds[c['id']] for c in compact})
    def record(): save(output/'report.json', report)
    def run(db, folder, stem, *, commands=(), queries=()):
        folder.mkdir(parents=True, exist_ok=True)
        if (folder/(stem+'-input.json')).exists():
            raise ValueError('Refuse duplicate attempt')
        raw = runtime.run_batch(runner, db, list(queries), folder, stem, commands=commands,
            runs=1, warmup=0, max_rows=20000000, timeout=600, guard=guard)
        save(folder/(stem+'-result.json'), raw)
        if raw.get('complete') is not True or raw.get('process_status') != 0:
            raise ValueError('Incomplete validation: ' + stem)
        return raw
    record()
    try:
        union = output/'union-db'
        runtime.clone_owned_database(database, union, 'compact count correctness validation')
        for candidate in compact:
            cid = candidate['id']; folder = output/'values'/cid
            run(union, folder, 'build', commands=builds[cid]['commands'])
            source, indexed = source_and_read(candidate, accesses[cid])
            raw = run(union, folder, 'compare', queries=[
                {'id': name, 'cypher': text, 'ordered': False, 'export_rows': False}
                for name, text in [('source', source), ('indexed', indexed)]])
            a, b = signature(raw, 'source'), signature(raw, 'indexed')
            good = a == b and a['rows'] > 0
            report['candidate_values'].append({'id': cid, 'status': 'passed' if good else 'failed',
                'source': a, 'indexed': b, 'presence_proof': accesses[cid]['presence_proof']})
            record();print({'candidate': cid, 'status': good, 'rows': a['rows']}, flush=True)
            if not good:
                raise ValueError('Compact candidate differs from its complete source')
        mid = 'M-person_like_count'
        match = prepared['counterparts'][mid]; cid = match['automatic_id'] + '-native'
        unit = next(u for u in prepared['manual_units'] if u['id'] == mid)
        for arm in ('manual', 'automatic'):
            folder = output/'isolated-person-like-count'/arm; db = folder/'db'
            folder.mkdir(parents=True)
            runtime.clone_owned_database(database, db, 'isolated compact count allocation comparison')
            run(db, folder, 'normalize', commands=['RETURN 1'])
            before = runtime.allocation_snapshot(db)
            run(db, folder, 'build', commands=prepared['manual_builds'][mid]['commands'] if arm == 'manual' else builds[cid]['commands'])
            run(db, folder, 'checkpoint', commands=['RETURN 1'])
            after = runtime.allocation_snapshot(db); growth = runtime.allocation_growth(before, after)
            save(folder/'before-allocation.json', before);save(folder/'after-allocation.json', after)
            save(folder/'allocation-growth.json', growth)
            sql = export_query(unit, match['comparison_recipe'], branches=None if arm == 'manual' else builds[cid]['branches'])
            raw = run(db, folder, 'values', queries=[{'id': 'values', 'cypher': sql, 'ordered': False, 'export_rows': False}])
            report['isolated'][arm] = {'actual_bytes': growth['allocated_file_growth_bytes'], 'signature': signature(raw, 'values')}
            record()
        assert report['isolated']['manual']['signature'] == report['isolated']['automatic']['signature']
        assert report['isolated']['automatic']['actual_bytes'] <= report['isolated']['manual']['actual_bytes']
        report['status'] = 'completed'
    finally:
        guard.verify(full=True)
        report['engine_unchanged'] = True
        report['baseline_unchanged'] = runtime.snapshot(database) == source_snapshot
        report['original_unchanged'] = runtime.snapshot(Path(session['database'])) == original_snapshot
        record()
    print({'status': report['status'], 'validated_candidates': len(compact), 'isolated': report['isolated']}, flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--previous', type=Path, required=True)
    parser.add_argument('--enumeration', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    validate(args.previous, args.enumeration, args.output)


if __name__ == '__main__':
    main()
