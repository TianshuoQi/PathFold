"""Reuse independent prices only for the identical metadata-only request.

verify_batch is read-only. batch copies immutable evidence and publishes its
reuse marker last, allowing verified partial copies to be resumed.
"""
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import tempfile

import yaml

from .generated_costs import batch_costs, file_hash
from .select import digest


PRICING_CORE = (
    'selection/estimate.py', 'selection/generated_costs.py',
    'myscripts/index_cost_preparation.py', 'myscripts/index_execution_costs.py',
    'myscripts/index_execution_work_model.py', 'myscripts/measure_index_runtime.py',
)
# These prepare requests or validate records, rather than extract numeric work.
# Check them where recorded; otherwise exact request equality covers prepared
# text/parameters, and the current strict batch_costs revalidates every raw row.
ADDITIONAL_RECORDED_CORE = (
    'myscripts/estimate_bi_index_costs.py', 'myscripts/index_execution_boundaries.py',
    'myscripts/index_runtime_workload.py',
)
STORAGE_SOURCE_FILES = (
    'plans/native-enumeration.json', 'plans/native-builds.json',
    'prepare/schema.yaml', 'prepare/statistics.json',
    'catalog/schema.yaml', 'catalog/statistics.json', 'catalog/completed.json',
)


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Duplicate key in reuse evidence: ' + key)
        result[key] = value
    return result


def _invalid_constant(value):
    raise ValueError('Non-finite JSON value in reuse evidence: ' + value)


def _json(data):
    return json.loads(data, object_pairs_hook=_object, parse_constant=_invalid_constant)


def read(path):
    return _json(Path(path).read_bytes())


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _zero(value):
    return type(value) is int and value == 0


def _hashes(mapping, description):
    _require(isinstance(mapping, dict) and mapping, 'Missing ' + description)
    for name, expected in mapping.items():
        _require(isinstance(name, str) and isinstance(expected, str)
                 and file_hash(name) == expected, description + ' changed: ' + str(name))


def storage_prices(source, override, candidate_ids):
    source = Path(source).resolve()
    path = Path(override).resolve() if override else source / 'catalog/completed.json'
    document = read(path)
    values = document['storage']
    ids = tuple(candidate_ids)
    _require(len(set(ids)) == len(ids) and all(isinstance(cid, str) and cid for cid in ids),
             'Candidate identities must be unique nonempty strings')
    _require(isinstance(values, dict) and set(values) == set(ids),
             'Storage prices must cover the unchanged candidate pool exactly')
    for cid, row in values.items():
        _require(isinstance(row, dict) and row.get('unit') == 'bytes'
                 and type(row.get('value')) is int and row['value'] > 0,
                 'Storage price must be a positive integer byte count: ' + cid)
    if override:
        p = document.get('provenance', {})
        _require(type(document.get('format_version')) is int and document['format_version'] == 1,
                 'Unsupported storage override format')
        _require(isinstance(p.get('source_root'), str) and Path(p['source_root']).resolve() == source,
                 'Storage override belongs to another source')
        for key in ('uses_measured_candidate_rows', 'uses_measured_candidate_space',
                    'uses_runtime_timings', 'changes_query_cost_cardinality', 'executes_queries'):
            _require(p.get(key) is False, 'Storage override must declare ' + key + '=false')
        for key in ('physical_builds', 'metadata_preparations'):
            _require(_zero(p.get(key)), 'Storage override must declare ' + key + '=0')
        _require(type(p.get('metadata_reserve_bytes')) is int and p['metadata_reserve_bytes'] >= 0,
                 'Storage metadata reserve must be a nonnegative integer')
        inputs = p.get('source_sha256', {})
        _require(isinstance(inputs, dict) and all(str(source / name) in inputs for name in STORAGE_SOURCE_FILES),
                 'Storage override lacks source candidate/schema/statistics identities')
        _hashes(inputs, 'Storage source provenance')
        _hashes(p.get('implementation_sha256'), 'Storage implementation provenance')
    return values


class PriceReuse:
    def __init__(self, root, engine_digest):
        self.root = Path(root).resolve()
        self.engine_digest = engine_digest
        manifest_path = self.root / 'manifest.json'
        complete_path = self.root / 'estimate-complete.json'
        manifest = read(manifest_path)
        completed = read(complete_path)
        _require(manifest.get('independent_price_reuse') is None,
                 'Price reuse must anchor an original independent pricing run, not a reused run')
        prior_engine = manifest.get('estimator_engine_digest', manifest.get('engine_digest'))
        _require(isinstance(engine_digest, str) and engine_digest and prior_engine == engine_digest,
                 'Reuse requires independent prices from the identical engine')
        contracts = {
            'explicit_generated_complete_queries':
                ('estimator_environment', 'runtime_measurements_used_for_selection', 'fill_metadata_registered'),
            'generated_explicit_complete_plan_no_implicit_rewrite_search':
                ('estimation_environment', 'query_latencies_used_for_selection', 'fill_source_metadata_registered'),
        }
        contract = contracts.get(manifest.get('pricing'))
        _require(contract is not None, 'Reuse requires a known independent generated-plan pricing contract')
        environment, timing_flag, fill_flag = contract
        _require(manifest.get(environment) == {'NEUG_DISABLE_INDEX_REWRITE': '1', 'NEUG_CARDINALITY_ESTIMATOR': 'selection'}
                 and manifest.get(timing_flag) is False and manifest.get(fill_flag) is True
                 and manifest.get('rewrite_costs_used_for_selection') is False,
                 'Reuse requires metadata-only pricing without rewrite prices or runtime timings')
        _require(completed.get('status') == 'passed' and _zero(completed.get('implicit_rewrite_searches'))
                 and _zero(completed.get('physical_builds')),
                 'Reuse requires completed independent prices without execution or implicit search')
        for document in (manifest, completed):
            for key in ('runtime_measurements_used_for_selection', 'query_latencies_used_for_selection',
                        'historical_query_prices_used_for_selection', 'query_latencies_used',
                        'validation_may_modify_selection_model', 'fill_definitions_executed',
                        'uses_runtime_timings', 'uses_implicit_rewrite_prices'):
                if key in document:
                    _require(document[key] is False, 'Independent price provenance contradicts ' + key)
            for key in ('executed_queries', 'query_executions', 'implicit_rewrite_searches_for_selection'):
                if key in document:
                    _require(_zero(document[key]), 'Independent price provenance contradicts ' + key)
        jobs = manifest.get('explicit_cost_jobs')
        _require(type(jobs) is int and jobs > 0 and type(completed.get('priced_jobs')) is int
                 and completed['priced_jobs'] == jobs, 'Independent pricing completion has an incomplete job set')
        if 'generated_plans' in manifest:
            _require(type(completed.get('generated_plans')) is int
                     and completed['generated_plans'] == manifest['generated_plans'],
                     'Generated-plan completion count changed')
        repo = Path(__file__).resolve().parents[1]
        implementation = manifest['implementation_sha256']
        self.core_hashes = {}
        for name in PRICING_CORE + ADDITIONAL_RECORDED_CORE:
            path = str(repo / name)
            if name not in PRICING_CORE and path not in implementation:
                continue
            _require(implementation.get(path) == file_hash(path), 'Independent pricing implementation changed: ' + name)
            self.core_hashes[path] = implementation[path]
        self.inputs = manifest['source_sha256']
        _require(isinstance(self.inputs, dict), 'Missing independent pricing source identities')
        self.run_hashes = {str(manifest_path): file_hash(manifest_path), str(complete_path): file_hash(complete_path)}
        self.provenance = dict(prior_run=str(self.root), manifest_sha256=self.run_hashes[str(manifest_path)],
            estimate_complete_sha256=self.run_hashes[str(complete_path)], engine_digest=engine_digest,
            price_kind='independent_generated_complete_query_work',
            uses_implicit_rewrite_prices=False, uses_runtime_timings=False,
            pricing_core_sha256=self.core_hashes,
            verification_scope='exact request and metadata; recorded pricing core; current strict raw-output revalidation')
        self._schema_cache = {}

    def _verify_run(self):
        _hashes(self.run_hashes, 'Prior pricing completion/manifest')
        _hashes(self.core_hashes, 'Independent pricing implementation')

    def verify_batch(self, number, request):
        """Return (recomputed costs, reuse evidence), with no filesystem writes."""
        _require(type(number) is int and number >= 0, 'Batch number must be a nonnegative integer')
        _require(isinstance(request, dict) and set(request) ==
                 {'schema', 'stats_path', 'queries', 'catalog_fills', 'checkpoint_every'},
                 'Reused batch must be a metadata-only explicit-query request')
        _require(type(request['checkpoint_every']) is int and request['checkpoint_every'] > 0
                 and isinstance(request['queries'], list) and request['queries']
                 and isinstance(request['catalog_fills'], list)
                 and all(isinstance(fill, str) and fill.strip()
                         and fill.strip().split(None, 1)[0].upper() == 'FILL'
                         for fill in request['catalog_fills']), 'Malformed independent pricing request')
        self._verify_run()
        source = self.root / 'estimated/batches' / f'{number:04d}'
        _require(not (source / 'reuse.json').exists() and not (source / 'reuse.json').is_symlink(),
                 'Price reuse must anchor an original independently prepared batch')
        old_request = read(source / 'input.json')
        request_hash = digest(request)
        _require(request_hash == digest(old_request), 'Reused pricing batch must have exactly the same metadata request')
        metadata = {}
        for key in ('schema', 'stats_path'):
            _require(isinstance(request[key], str) and Path(request[key]).is_absolute(),
                     'Reused pricing metadata must use its recorded absolute path')
            path = Path(request[key])
            expected = self.inputs.get(str(path))
            _require(expected is not None and expected == file_hash(path), 'Reused pricing metadata changed: ' + key)
            metadata[str(path)] = expected
        checkpoint_path = source / 'completed.json'
        checkpoint_bytes = checkpoint_path.read_bytes()
        completed = _json(checkpoint_bytes)
        checkpoint_hash = hashlib.sha256(checkpoint_bytes).hexdigest()
        _require(completed['request_sha256'] == request_hash and completed['engine_digest'] == self.engine_digest,
                 'Reused batch checkpoint identity changed')
        checksums = completed['files_sha256']
        _require(isinstance(checksums, dict), 'Missing raw pricing evidence hashes')
        content, evidence_hashes = {}, {}
        for name in ('input.json', 'result.json', 'costs.json'):
            candidates = [checksums[key] for key in (name, str(source / name)) if key in checksums]
            if name == 'input.json' and not candidates:
                continue  # Old wrappers pinned the complete request by digest.
            _require(candidates and all(value == candidates[0] for value in candidates),
                     'Missing or ambiguous raw pricing evidence hash: ' + name)
            data = (source / name).read_bytes()
            actual = hashlib.sha256(data).hexdigest()
            _require(candidates[0] == actual, 'Reused raw price evidence changed: ' + name)
            if name != 'input.json':
                content[name], evidence_hashes[name] = _json(data), actual
        raw = content['result.json']
        _require(raw.get('catalog_definition_source') == 'explicit_catalog_fills'
                 and raw.get('stats_path') == request['stats_path']
                 and digest(raw.get('statistics')) == digest(read(request['stats_path'])),
                 'Raw price output has different statistics or catalog metadata provenance')
        schema_text = raw.get('schema_yaml')
        _require(isinstance(schema_text, str), 'Raw price output has no schema evidence')
        schema_key = (metadata[request['schema']], hashlib.sha256(schema_text.encode()).hexdigest())
        if schema_key not in self._schema_cache:
            _require(digest(yaml.safe_load(schema_text)) == digest(yaml.safe_load(Path(request['schema']).read_text())),
                     'Raw price output has different schema metadata')
            self._schema_cache[schema_key] = True
        costs = batch_costs(request['queries'], raw, fills=request['catalog_fills'])
        _require(digest(costs) == digest(content['costs.json']),
                 'Reused costs disagree with the independent raw output')
        elapsed = completed.get('elapsed_seconds')
        _require(type(elapsed) in (int, float) and math.isfinite(elapsed) and elapsed >= 0,
                 'Original metadata preparation duration is missing or invalid')
        self._verify_run()
        _hashes(metadata, 'Reused pricing metadata')
        _require(file_hash(checkpoint_path) == checkpoint_hash, 'Prior checkpoint changed during verification')
        evidence = dict(**self.provenance, prior_batch=str(source), request_sha256=request_hash,
            prior_checkpoint_sha256=checkpoint_hash, original_preparation_seconds=elapsed,
            new_metadata_preparations=0, independently_validated_jobs=len(costs),
            metadata_sha256=metadata, files_sha256=evidence_hashes)
        return costs, evidence

    @staticmethod
    def _copy_evidence(source, target, expected):
        _require(not target.is_symlink(), 'Refusing a symlink reuse destination: ' + str(target))
        if target.exists():
            _require(target.is_file() and file_hash(target) == expected,
                     'Refusing to replace different reuse evidence: ' + str(target))
            return
        # Publish without overwriting. Interrupted matching partial copies can
        # be resumed; an incomplete temporary file is never a valid target.
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(prefix='.reuse-', dir=target.parent, delete=False) as out:
                temporary = Path(out.name)
                with source.open('rb') as inp:
                    shutil.copyfileobj(inp, out)
                out.flush()
                os.fsync(out.fileno())
            _require(file_hash(temporary) == expected, 'Copied price evidence changed during reuse: ' + str(source))
            try:
                os.link(temporary, target)
            except FileExistsError:
                _require(not target.is_symlink() and target.is_file() and file_hash(target) == expected,
                         'Concurrent reuse destination has different evidence: ' + str(target))
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def batch(self, number, request, destination):
        costs, evidence = self.verify_batch(number, request)
        source = Path(evidence['prior_batch'])
        destination = Path(destination).resolve()
        _require(destination != self.root and self.root not in destination.parents,
                 'Reused evidence must be written outside the immutable prior run')
        destination.mkdir(parents=True, exist_ok=True)
        input_path, marker = destination / 'input.json', destination / 'reuse.json'
        if input_path.exists() or input_path.is_symlink():
            _require(not input_path.is_symlink() and digest(read(input_path)) == digest(request),
                     'Reuse destination has another input request')
        if marker.exists() or marker.is_symlink():
            _require(not marker.is_symlink() and digest(read(marker)) == digest(evidence),
                     'Reuse destination has different provenance')
        for name, expected in evidence['files_sha256'].items():
            target = destination / name
            _require(not target.is_symlink() and (not target.exists()
                     or target.is_file() and file_hash(target) == expected),
                     'Refusing to replace different reuse evidence: ' + str(target))
        for name, expected in evidence['files_sha256'].items():
            self._copy_evidence(source / name, destination / name, expected)
        self._verify_run()
        _hashes(evidence['metadata_sha256'], 'Reused pricing metadata')
        _require(file_hash(source / 'completed.json') == evidence['prior_checkpoint_sha256'],
                 'Prior checkpoint changed during copy')
        for name, expected in evidence['files_sha256'].items():
            _require(file_hash(source / name) == expected and file_hash(destination / name) == expected,
                     'Raw reuse evidence changed during copy: ' + name)
        # The marker is written last and equals verify_batch's evidence exactly.
        if not marker.exists():
            data = (json.dumps(evidence, indent=2, ensure_ascii=False) + '\n').encode()
            temporary = None
            try:
                with tempfile.NamedTemporaryFile(prefix='.reuse-marker-', dir=destination, delete=False) as out:
                    temporary = Path(out.name)
                    out.write(data)
                self._copy_evidence(temporary, marker, hashlib.sha256(data).hexdigest())
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
        return costs
