"""Validate completed physical catalogs and their complete reuse ancestry.

This module reads JSON evidence only. It neither clones databases nor inherits
query timings. A fresh catalog terminates the chain at its selected.json engine;
an intermediate reuse record cannot replace that fact with its own assertion.
"""
import hashlib
import json
import math
from pathlib import Path

from .select import digest


def require(condition, message):
    if not condition:
        raise ValueError(message)


def file_hash(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def recheck_hashes(hashes, configuration_paths=()):
    for name, expected in hashes.items():
        require(file_hash(name) == expected,
                'Frozen materialization evidence changed: ' + str(name))
    for folder in configuration_paths:
        require(not (Path(folder) / 'DO_NOT_REUSE_OR_MEASURE.json').exists(),
                'Materialized catalog is explicitly quarantined: ' + str(folder))


def snapshot(value):
    require(isinstance(value, list) and bool(value),
            'Materialization source database snapshot is missing')
    names = set()
    for row in value:
        require(isinstance(row, list) and len(row) == 3 and
                isinstance(row[0], str) and bool(row[0]) and row[0] not in names and
                type(row[1]) is int and row[1] >= 0 and type(row[2]) is int,
                'Invalid materialization database snapshot')
        names.add(row[0])
    return value


def storage(deployment, selected):
    require(deployment.get('selected') == selected and
            isinstance(deployment.get('storage'), dict) and
            set(deployment['storage']) == set(selected),
            'Materialization has incomplete selected/storage coverage')
    total, allocated, allowance = 0, 0, 0
    for entry in deployment['storage'].values():
        require(isinstance(entry, dict) and entry.get('unit') == 'bytes',
                'Invalid physical storage unit')
        fields = ('value', 'allocated_file_growth_bytes', 'metadata_allowance_bytes')
        require(all(type(entry.get(key)) is int and entry[key] >= 0 for key in fields) and
                isinstance(entry.get('file_growth_bytes'), dict) and
                all(isinstance(name, str) and type(value) is int and value >= 0
                    for name, value in entry['file_growth_bytes'].items()) and
                sum(entry['file_growth_bytes'].values()) == entry['allocated_file_growth_bytes'] and
                entry['value'] == entry['allocated_file_growth_bytes'] + entry['metadata_allowance_bytes'],
                'Physical storage accounting differs')
        total += entry['value']
        allocated += entry['allocated_file_growth_bytes']
        allowance += entry['metadata_allowance_bytes']
    require(type(deployment.get('storage_bytes')) is int and deployment['storage_bytes'] == total,
            'Physical storage total differs')
    for key, expected in (('allocated_growth_bytes', allocated), ('metadata_allowance_bytes', allowance)):
        require(key not in deployment or deployment[key] == expected,
                'Physical storage aggregate differs: ' + key)
    snapshot(deployment.get('database_snapshot'))
    wall = deployment.get('build_wall_seconds')
    require(type(wall) in (int, float) and math.isfinite(wall) and wall >= 0,
            'Materialization build completion is missing')


class _Proof:
    def __init__(self, selected, builds_sha256, database, database_snapshot):
        require(isinstance(selected, list) and selected == sorted(set(selected)) and
                all(isinstance(cid, str) and cid for cid in selected),
                'Invalid materialization selection')
        require(isinstance(database, str) and bool(database),
                'Materialization source database snapshot is missing')
        self.selected, self.builds_sha256 = selected, builds_sha256
        self.database, self.database_snapshot = database, snapshot(database_snapshot)
        self.hashes, self.active, self.folders = {}, set(), set()

    def load(self, path):
        path = Path(path).resolve()
        data = path.read_bytes()
        actual = hashlib.sha256(data).hexdigest()
        require(str(path) not in self.hashes or self.hashes[str(path)] == actual,
                'Frozen materialization evidence changed: ' + str(path))
        self.hashes[str(path)] = actual
        return json.loads(data)

    def hashes_match(self, values):
        require(isinstance(values, dict) and bool(values),
                'Materialization provenance hashes are missing')
        normalized = {}
        for path, expected in values.items():
            require(isinstance(path, str) and isinstance(expected, str) and len(expected) == 64 and
                    all(c in '0123456789abcdef' for c in expected),
                    'Invalid materialization evidence hash')
            name = str(Path(path).resolve())
            require(name not in normalized, 'Duplicate materialization evidence path')
            normalized[name] = expected
            self.load(name)
            require(self.hashes[name] == expected,
                    'Frozen materialization evidence changed: ' + name)
        return normalized

    def source_identity(self, cfg):
        require(isinstance(cfg, dict) and cfg.get('database') == self.database and
                cfg.get('database_snapshot') == self.database_snapshot,
                'Materialization source database snapshot differs or is missing')

    def identity(self, value, engine):
        require(value.get('selected') == self.selected and
                isinstance(engine, str) and bool(engine) and value.get('engine_digest') == engine and
                value.get('builds_sha256') == self.builds_sha256,
                'Materialization definitions or engine provenance changed')

    def enter(self, folder):
        folder = Path(folder).resolve()
        require(folder not in self.active, 'Cyclic materialization reuse evidence')
        require(not (folder / 'DO_NOT_REUSE_OR_MEASURE.json').exists(),
                'Materialized catalog is explicitly quarantined: ' + str(folder))
        self.active.add(folder)
        self.folders.add(folder)
        return folder

    def completed(self, folder, source_experiment, campaign_results, expected_engine=None):
        folder = self.enter(folder)
        try:
            experiment, results = self.load(source_experiment), self.load(campaign_results)
            self.source_identity(experiment)
            cfg = results.get('configuration', {})
            self.source_identity(cfg)
            engine = cfg.get('engine_digest')
            require(expected_engine is None or engine == expected_engine,
                    'Materialization source measurement engine differs')
            identity, deployment = self.load(folder / 'selected.json'), self.load(folder / 'build-complete.json')
            self.identity(identity, engine)
            storage(deployment, self.selected)
            require(any(row.get('status') == 'passed' and
                        sorted(row.get('selected', [])) == self.selected and
                        len(row.get('selected', [])) == len(self.selected) and
                        isinstance(row.get('configuration_path'), str) and
                        Path(row['configuration_path']).resolve() == folder and
                        type(row.get('actual_storage_bytes')) is int and
                        row['actual_storage_bytes'] == deployment['storage_bytes']
                        for row in results.get('results', [])),
                    'Materialization lacks a passed source campaign row with matching catalog/space')
            reused = (folder / 'reuse.json').is_file()
            require(bool(deployment.get('materialization_reused')) == reused,
                    'Materialization reuse evidence is missing or unrecorded')
            if reused:
                builder = self.reused(folder, identity, deployment, engine)['materialization_engine_digest']
            else:
                require(not deployment.get('source_configuration'),
                        'Fresh materialization has an unrecorded source configuration')
                builder = engine
            return dict(materialization_engine_digest=builder, measurement_engine_digest=engine,
                        deployment=deployment)
        finally:
            self.active.remove(folder)

    def reused(self, folder, identity, deployment, engine):
        record = self.load(folder / 'reuse.json')
        self.identity(identity, engine)
        storage(deployment, self.selected)
        require(deployment.get('materialization_reused') is True and
                record.get('selected') == self.selected and
                record.get('measurement_engine_digest') == engine and
                record.get('builds_sha256') == self.builds_sha256 and
                record.get('actual_storage_bytes') == deployment['storage_bytes'] and
                record.get('timing_samples_reused') is False and deployment['build_wall_seconds'] == 0,
                'Reused materialization identity, space or timing policy differs')
        require(record.get('source_database') == self.database and
                record.get('source_database_snapshot_sha256') == digest(self.database_snapshot),
                'Reused materialization source database snapshot differs')
        fields = ('source_configuration', 'source_experiment', 'source_campaign_results',
                  'source_measurement_engine_digest', 'source_materialization_engine_digest')
        require(all(isinstance(record.get(key), str) and record[key] for key in fields),
                'Incomplete materialization ancestry: source experiment/campaign/engine is missing')
        previous = Path(record['source_configuration']).resolve()
        require(previous not in self.active, 'Cyclic materialization reuse evidence')
        require(isinstance(deployment.get('source_configuration'), str) and
                Path(deployment['source_configuration']).resolve() == previous,
                'Reused materialization source configuration differs')
        hashes = self.hashes_match(record.get('source_json_sha256'))
        required = {previous / 'selected.json', previous / 'build-complete.json',
                    Path(record['source_experiment']).resolve(), Path(record['source_campaign_results']).resolve()}
        if (previous / 'reuse.json').is_file():
            required.update((previous / 'reuse.json', previous / 'clone-complete.json'))
        require(all(str(path) in hashes for path in required),
                'Materialization ancestry omitted required source evidence')
        prior = self.completed(previous, record['source_experiment'], record['source_campaign_results'],
                               record['source_measurement_engine_digest'])
        require(record['source_materialization_engine_digest'] == prior['materialization_engine_digest'],
                'Original materialization engine differs from its initial selected record')
        prior_deployment = prior['deployment']
        require(prior_deployment['storage'] == deployment['storage'] and
                prior_deployment['storage_bytes'] == deployment['storage_bytes'],
                'Reused physical storage differs from its source deployment')
        original_wall = prior_deployment.get('historical_build_wall_seconds', prior_deployment['build_wall_seconds'])
        require(deployment.get('historical_build_wall_seconds') == original_wall,
                'Original physical build duration was lost in the reuse chain')
        clone = self.load(folder / 'clone-complete.json')
        require(isinstance(clone.get('source'), str) and
                Path(clone['source']).resolve() == previous / 'database' and
                clone.get('source_snapshot') == prior_deployment['database_snapshot'] and
                clone.get('clone_snapshot') == deployment['database_snapshot'],
                'Materialization clone snapshot is not linked to its source deployment')
        ignored = {'.index-runtime-sandbox', 'neugdb.lock'}
        retained = lambda value: [row for row in value if row[0] not in ignored]
        require(retained(clone['source_snapshot']) == retained(clone['clone_snapshot']),
                'Cloned graph/catalog file snapshot differs from its source')
        return dict(materialization_engine_digest=prior['materialization_engine_digest'],
                    measurement_engine_digest=engine, deployment=deployment, reuse=record)


def validate_source(folder, selected, builds_sha256, database, database_snapshot,
                    source_experiment, campaign_results):
    proof = _Proof(selected, builds_sha256, database, database_snapshot)
    result = proof.completed(folder, source_experiment, campaign_results)
    return {**result, 'source_json_sha256': proof.hashes,
            'configuration_paths': sorted(str(path) for path in proof.folders)}


def validate_reuse(folder, selected, builds_sha256, database, database_snapshot, engine):
    proof = _Proof(selected, builds_sha256, database, database_snapshot)
    folder = proof.enter(folder)
    try:
        result = proof.reused(folder, proof.load(folder / 'selected.json'),
                              proof.load(folder / 'build-complete.json'), engine)
        return {**result, 'evidence_sha256': proof.hashes}
    finally:
        proof.active.remove(folder)
