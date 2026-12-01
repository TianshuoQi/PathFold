"""Export storage-only budget prices from archived, independent source metadata.

No query planning, implicit rewriting, FILL, runtime measurement or candidate
row observations are performed. Existing query-cost inputs are never changed.
"""
import argparse
import hashlib
import json
from pathlib import Path

import yaml

from myscripts.index_native_materialization import physical_source_enumeration
from myscripts.rewrite_index_query import query_stages

from .budget import POLICY, budget_value, price_candidate_storage, reprice_candidates


def _deployed_sources(build):
    """Source queries of the FILL commands that a build actually executes."""
    sources = []
    for command in build.get('commands', []):
        text = command.strip()
        if not text.upper().startswith('FILL '):
            continue
        begin, end = text.find('FROM ('), text.rfind(')')
        if begin < 0 or end <= begin:
            raise ValueError('Cannot read the deployed FILL source: ' + text[:80])
        sources.append(text[begin + len('FROM ('):end].strip())
    return sources


def deployed_physical_candidate(candidate, build):
    """Align the priced source with the deployed FILL definition.

    Compatibility rewrites may deploy `RETURN DISTINCT key, true` for a
    candidate enumerated as `RETURN key`. The native binder then keeps an
    INT64 witness count per dense slot, so storage must be priced from the
    deployed shape. Query-cost cardinalities are not changed.
    """
    if build is None:
        return candidate, None
    deployed = _deployed_sources(build)
    source = candidate['source_query'].strip().rstrip(';')
    stages = query_stages(source)
    if not deployed or not stages or stages[-1]['distinct']:
        return candidate, None
    if not all(query_stages(text)[-1]['distinct'] for text in deployed):
        return candidate, None
    # `projection` is the offset of the final RETURN keyword.
    head, tail = source[:stages[-1]['projection']], source[stages[-1]['projection']:]
    if not tail.upper().startswith('RETURN') or not tail[len('RETURN'):][:1].isspace():
        raise ValueError('Cannot align a deployed DISTINCT projection: ' + candidate['id'])
    aligned = head + 'RETURN DISTINCT ' + tail[len('RETURN'):].lstrip()
    if not query_stages(aligned)[-1]['distinct']:
        raise ValueError('Deployed DISTINCT alignment did not parse: ' + candidate['id'])
    return dict(candidate, source_query=aligned), 'deployed_return_distinct'


SOURCE_FILES = ('enumeration/result.json', 'enumeration/budget/storage-estimates.json',
    'plans/native-enumeration.json', 'plans/native-builds.json',
    'prepare/schema.yaml', 'prepare/statistics.json',
    'catalog/schema.yaml', 'catalog/statistics.json', 'catalog/completed.json')


def file_hash(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def read(path):
    return json.loads(Path(path).read_text())


def export(source, output, *, metadata_reserve_bytes=16384, builds=None):
    source, output = Path(source).resolve(), Path(output).resolve()
    if source == output or source in output.parents:
        raise ValueError('Storage override must not modify the frozen source directory')
    reserve = budget_value(metadata_reserve_bytes)
    inputs = {str(source / name): file_hash(source / name) for name in SOURCE_FILES}
    deployed_builds = None
    if builds is not None:
        builds = Path(builds).resolve()
        inputs[str(builds)] = file_hash(builds)
        deployed_builds = read(builds)
    enumeration = read(source / 'enumeration/result.json')
    previous = read(source / 'enumeration/budget/storage-estimates.json')
    native = read(source / 'plans/native-enumeration.json')
    catalog = read(source / 'catalog/completed.json')
    mapping = {c['id']: c['enumerated_candidate_id'] for c in native['candidates']}
    if set(mapping) != set(catalog['storage']) or len(set(mapping.values())) != len(mapping):
        raise ValueError('Native candidates and archived storage pool must agree exactly')
    required = set(mapping.values())
    enumeration = dict(enumeration, candidates=[c for c in enumeration['candidates'] if c['id'] in required])
    if {c['id'] for c in enumeration['candidates']} != required:
        raise ValueError('An archived native candidate has no original definition')
    estimates = reprice_candidates(enumeration, previous, read(source / 'prepare/statistics.json'),
                                   yaml.safe_load((source / 'prepare/schema.yaml').read_text()))
    aligned = {}
    if deployed_builds is not None:
        statistics = read(source / 'prepare/statistics.json')
        schema = yaml.safe_load((source / 'prepare/schema.yaml').read_text())
        physical = {c['id']: c for c in physical_source_enumeration(enumeration)['candidates']}
        for cid, original in mapping.items():
            if cid not in deployed_builds:
                raise ValueError('Deployed builds do not cover candidate: ' + cid)
            candidate, reason = deployed_physical_candidate(physical[original], deployed_builds[cid])
            if reason:
                estimate = price_candidate_storage(
                    candidate, {'rows': previous[original]['estimated_source_rows']}, statistics, schema)
                estimates[original] = {**estimates[original], **estimate}
                aligned[cid] = reason
    storage = {}
    for cid, original in mapping.items():
        estimate = estimates[original]
        if any(estimate[key] != previous[original][key]
               for key in ('estimated_source_rows', 'estimated_materialized_rows')):
            raise ValueError('Storage repricing changed a query-cost point cardinality: ' + cid)
        storage[cid] = dict(unit='bytes', value=estimate['estimated_bytes'] + reserve,
            provenance=POLICY + '+additional_catalog_file_block_reserve_per_candidate_v1',
            evidence='metadata_estimate_with_row_bound', is_proven_bound=False,
            source_point_rows=estimate['estimated_source_rows'],
            storage_budget_rows=estimate['storage_budget_rows'],
            storage_row_bound=estimate['storage_row_bound'],
            physical_estimate=estimate['physical_estimate'],
            deployed_definition_alignment=aligned.get(cid))
    repo = Path(__file__).resolve().parents[1]
    modules = ['selection/storage_bound_prices.py', 'selection/budget.py', 'selection/select.py',
        'myscripts/index_native_storage_model.py', 'myscripts/estimate_bi_index_costs.py',
        'myscripts/estimate_native_index_costs.py', 'myscripts/rewrite_index_query.py',
        'myscripts/export_index_fill_document.py']
    modules += [str(p.relative_to(repo)) for p in sorted((repo / 'myscripts').glob('index_native_*.py'))]
    implementations = {str(repo / name): file_hash(repo / name) for name in sorted(set(modules))}
    if any(file_hash(path) != expected for path, expected in inputs.items()):
        raise ValueError('Source metadata changed during storage repricing')
    document = dict(format_version=1, storage=storage, provenance=dict(
        policy=POLICY, source_root=str(source), source_sha256=inputs,
        implementation_sha256=implementations, metadata_reserve_bytes=reserve,
        candidate_pool='exactly_the_archived_native_pool_without_new_budget_pruning',
        uses_measured_candidate_rows=False, uses_measured_candidate_space=False,
        uses_runtime_timings=False, changes_query_cost_cardinality=False,
        executes_queries=False, physical_builds=0, metadata_preparations=0,
        row_bound_contract='validated generator unique-key carrier contract; flat-source binding upper bounds',
        byte_bound_limitations='STRING payload prior and additive metadata allowance remain estimates'),
        deployed_builds=None if builds is None else str(builds),
        deployed_definition_alignments=aligned,
        comparison=dict(candidate_count=len(storage), unchanged_point_cardinalities=len(storage),
            increased_prices=sum(v['value'] > catalog['storage'][k]['value'] for k, v in storage.items()),
            decreased_prices=sum(v['value'] < catalog['storage'][k]['value'] for k, v in storage.items()),
            equal_prices=sum(v['value'] == catalog['storage'][k]['value'] for k, v in storage.items())))
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open('x') as stream:
        json.dump(document, stream, indent=2, sort_keys=True)
        stream.write('\n')
    return document


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--metadata-reserve-bytes', default=16384, type=int)
    parser.add_argument('--builds', type=Path,
                        help='Deployed native builds; storage follows their FILL definitions')
    args = parser.parse_args()
    result = export(args.source, args.output, metadata_reserve_bytes=args.metadata_reserve_bytes,
                    builds=args.builds)
    print(json.dumps(result['comparison'], sort_keys=True))


if __name__ == '__main__':
    main()
