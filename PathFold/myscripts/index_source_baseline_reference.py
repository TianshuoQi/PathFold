"""Verify and reuse immutable original-database read evidence across catalogs.

Only baseline-* from completed training, or original-* from completed deployment,
are eligible. Catalog/control/alternative timings are never imported here.
"""
import copy
import hashlib
import json
import os
from pathlib import Path

if __package__:
    from .index_runtime_batches import INDEX_REWRITE_POLICY, fingerprint, dump
    from .index_runtime_costs import summarize_samples, query_sha256
else:
    from index_runtime_batches import INDEX_REWRITE_POLICY, fingerprint, dump
    from index_runtime_costs import summarize_samples, query_sha256


REFERENCE_POLICY = 'verified_original_database_baseline_reference_v1'


def file_hash(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class SourceBaselineReference:
    def __init__(self, source, target, *, database, dataset, engine, runs,
                 query_batch_size, max_rows, timeout, retry_policy, warmup=1):
        self.source, self.target = Path(source).resolve(), Path(target).resolve()
        if self.source == self.target:
            raise ValueError('Source baseline reference must be a different completed directory')
        self.engine, self.timeout, self.retry_policy = engine, timeout, retry_policy
        if isinstance(runs, bool) or not isinstance(runs, int) or runs < 1:
            raise ValueError('Source baseline timed runs must be a positive integer')
        if isinstance(warmup, bool) or not isinstance(warmup, int) or warmup < 0:
            raise ValueError('Source baseline warmup runs must be a nonnegative integer')
        self.expected = {'database': str(Path(database).resolve()), 'runs': runs,
                         'warmup': warmup, 'max_rows': max_rows,
                         'index_rewrite_policy': INDEX_REWRITE_POLICY, 'commands': []}
        if query_batch_size <= 1:
            raise ValueError('Source baseline references require query-batch-size > 1')
        if (self.source / 'collection-session.json').is_file():
            self.kind, self.prefix = 'training', 'baseline-'
            names = ['collection-session.json', 'runtime-report.json', 'evaluation.json', 'cost-profile.json']
            self.session = self.read('collection-session.json')
            profile, report = self.read('cost-profile.json'), self.read('runtime-report.json')
            context = profile['context']
            evaluation = self.read('evaluation.json')
            if evaluation.get('context', {}).get('fingerprints') != context.get('fingerprints'):
                raise ValueError('Source training completion artifacts have inconsistent contexts')
            if report.get('collection', {}).get('changes_original_database') is not False:
                raise ValueError('Source training lacks completed original-database validation')
            if self.session.get('database') != self.expected['database']:
                raise ValueError('Source baseline database path differs')
            for field, value in (('dataset', dataset), ('engine', engine)):
                if self.session.get(field) != value:
                    raise ValueError('Source baseline ' + field + ' differs')
        elif (self.source / 'deployment-session.json').is_file():
            self.kind, self.prefix = 'deployment', 'original-'
            names = ['deployment-session.json', 'deployment-report.json', 'deployment-completed.json']
            self.session = self.read('deployment-session.json')
            completed = self.read('deployment-completed.json')
            context = completed['context']
            if (completed.get('session_sha256') != fingerprint(self.session) or
                    completed.get('report_sha256') != file_hash(self.source / 'deployment-report.json') or
                    completed.get('dataset_after') != dataset or
                    completed.get('database') != self.expected['database']):
                raise ValueError('Source deployment lacks a matching completed unchanged-database certificate')
        else:
            raise ValueError('Source baseline reference has no recognized completed session')
        for field, value in (('dataset', dataset), ('engine', engine)):
            if context.get('fingerprints', {}).get(field) != value:
                raise ValueError('Source baseline context ' + field + ' differs')
        for field, value in (('runs', runs), ('max_rows', max_rows),
                             ('query_batch_size', query_batch_size),
                             ('index_rewrite_policy', INDEX_REWRITE_POLICY)):
            if self.session.get(field, 1 if field == 'query_batch_size' else None) != value:
                raise ValueError('Source baseline session differs: ' + field)
        if self.session.get('warmup', 1) != warmup:
            raise ValueError('Source baseline session differs: warmup')
        if 'measurement_protocol' in context and context['measurement_protocol'] != {'timed_runs': runs, 'warmup_runs': warmup}:
            raise ValueError('Source baseline measurement protocol differs')
        if self.kind == 'deployment' and self.session.get('timeout_seconds') != timeout:
            raise ValueError('Source baseline initial timeout differs')
        policy_path = self.source / 'retry-policy.json'
        actual_policy = self.read('retry-policy.json') if policy_path.is_file() else None
        if actual_policy != retry_policy:
            raise ValueError('Source baseline retry policy differs')
        if actual_policy is not None:
            names.append('retry-policy.json')
        expected_resources = fingerprint([os.uname().nodename, 1, runs, query_batch_size, INDEX_REWRITE_POLICY])
        if warmup != 1:
            expected_resources = fingerprint([expected_resources, {'warmup_runs': warmup}])
        if retry_policy is not None:
            expected_resources = fingerprint([expected_resources, retry_policy])
        if context.get('fingerprints', {}).get('resources') != expected_resources:
            raise ValueError('Source baseline resource fingerprint differs')
        self.identity = {'policy': REFERENCE_POLICY, 'directory': str(self.source), 'kind': self.kind,
                         'files': {name: file_hash(self.source / name) for name in names}}
        self.identity_stats = {name: self.file_stat(name) for name in names}
        self.context = context
        self.manifest_path = self.target / 'source-baseline-reference.json'
        self.records = {}
        if self.manifest_path.exists():
            existing = json.loads(self.manifest_path.read_text())
            if existing['source'] != self.identity:
                raise ValueError('Existing source baseline reference identity differs')
            self.records = existing['queries']
        self.persist()

    def read(self, name):
        path = self.source / name
        if not path.is_file():
            raise ValueError('Source baseline reference is incomplete: ' + name)
        return json.loads(path.read_text())

    def persist(self):
        dump(self.manifest_path, {'policy': REFERENCE_POLICY, 'source': self.identity,
            'scope': 'Original source-database reads only; every target catalog baseline and policy is measured independently',
            'queries': self.records})

    def file_stat(self, name):
        info = (self.source / name).stat()
        return info.st_size, info.st_mtime_ns, info.st_ino

    def verify(self, *, full=False):
        for name, before in self.identity_stats.items():
            if self.file_stat(name) != before:
                raise ValueError('Source baseline reference identity changed during collection: ' + name)
        if full:
            evidence = dict(self.identity['files'])
            for record in self.records.values():
                evidence.update(record.get('files', {}))
            for name, expected in evidence.items():
                if file_hash(self.source / name) != expected:
                    raise ValueError('Source baseline evidence changed during collection: ' + name)

    def lookup(self, query_id, query):
        self.verify()
        if not isinstance(query_id, str) or Path(query_id).name != query_id:
            raise ValueError('Source baseline query identity must be a simple identifier')
        if query.get('online_commands') or query.get('export_rows'):
            raise ValueError('Source baseline reference accepts ordinary non-exporting reads only')
        stem = self.prefix + query_id
        if not (self.source / (stem + '-checkpoint.json')).is_file():
            self.record(query_id, {'status': 'missing_reference', 'reason': 'No source original-query checkpoint'})
            return None
        names = [stem + suffix for suffix in ('-input.json', '-output.json', '-checkpoint.json')]
        job = self.read(stem + '-input.json')
        if any(job.get(key) != value for key, value in self.expected.items()):
            raise ValueError('Source baseline original-query job settings differ: ' + query_id)
        if len(job.get('queries', [])) != 1:
            raise ValueError('Source baseline evidence must contain one original query')
        source_query = job['queries'][0]
        if ({key: value for key, value in source_query.items() if key != 'id'} !=
                {key: value for key, value in query.items() if key != 'id'}):
            raise ValueError('Source baseline complete query/ordered/export contract differs: ' + query_id)
        checkpoint = self.read(stem + '-checkpoint.json')
        source_context = fingerprint(self.session)
        if checkpoint.get('key') != fingerprint([job, self.timeout, source_context, self.engine]):
            raise ValueError('Source baseline initial checkpoint fingerprint differs: ' + query_id)
        raw = self.read(stem + '-output.json')
        if raw != checkpoint.get('result'):
            raise ValueError('Source baseline output differs from checkpoint: ' + query_id)
        if raw.get('process_status') == 'timeout' and self.retry_policy is not None:
            retry_stem = 'retries/' + stem
            if not (self.source / (retry_stem + '-checkpoint.json')).is_file():
                self.record(query_id, {'status': 'missing_reference', 'reason': 'Source timeout has no completed retry',
                                      'files': {name: file_hash(self.source / name) for name in names}})
                return None
            extra = [retry_stem + suffix for suffix in ('-initial-failure.json', '-input.json', '-output.json', '-checkpoint.json', '-retry-result.json')]
            names += extra
            if self.read(retry_stem + '-initial-failure.json') != raw:
                raise ValueError('Source baseline retry has different original failure evidence')
            retry_job = self.read(retry_stem + '-input.json')
            if retry_job != job:
                raise ValueError('Source baseline retry changed the query or resource settings')
            retry_context = fingerprint({'parent_cache_context': source_context,
                'initial_timeout_seconds': self.timeout,
                'retry_timeout_seconds': self.retry_policy['retry_timeout_seconds'],
                'retry_policy_sha256': fingerprint(self.retry_policy)})
            retry_checkpoint = self.read(retry_stem + '-checkpoint.json')
            if retry_checkpoint.get('key') != fingerprint([retry_job, self.retry_policy['retry_timeout_seconds'], retry_context, self.engine]):
                raise ValueError('Source baseline retry checkpoint fingerprint differs')
            raw = self.read(retry_stem + '-output.json')
            if retry_checkpoint.get('result') != raw:
                raise ValueError('Source baseline retry output differs from checkpoint')
            final = self.read(retry_stem + '-retry-result.json')
            bare = copy.deepcopy(final)
            provenance = bare.pop('retry_provenance', None)
            bare.pop('checkpoint_reused', None)
            for row in bare.get('queries', []):
                if row.pop('retry_provenance', None) != provenance:
                    raise ValueError('Source baseline retry provenance differs within result')
            expected_provenance = {'policy': self.retry_policy['policy'],
                'policy_sha256': fingerprint(self.retry_policy), 'attempt': 1,
                'initial_timeout_seconds': self.timeout,
                'retry_timeout_seconds': self.retry_policy['retry_timeout_seconds'],
                'initial_process_status': 'timeout',
                'initial_evidence': str((self.source / (retry_stem + '-initial-failure.json')).resolve()),
                'retry_checkpoint': str((self.source / (retry_stem + '-checkpoint.json')).resolve())}
            if bare != raw or provenance != expected_provenance:
                raise ValueError('Source baseline retry result/provenance differs')
            raw = final
        evidence = {'files': {name: file_hash(self.source / name) for name in names},
                    'source_query_id': source_query['id'], 'target_query_id': query['id'],
                    'query_sha256': query_sha256(query['cypher']),
                    'identity_remapping': 'Only runner query ID labels are remapped; complete Cypher and all execution settings are identical'}
        if (not raw.get('complete') or raw.get('process_status') != 0 or
                len(raw.get('queries', [])) != 1 or not raw['queries'][0].get('ok')):
            self.record(query_id, {'status': 'unknown_reference', **evidence})
            return None
        row = raw['queries'][0]
        if row.get('id') != source_query['id'] or not isinstance(row.get('columns'), list) or not isinstance(row.get('types'), list) or len(row['columns']) != len(row['types']):
            raise ValueError('Source baseline result identity/columns/types are invalid')
        phases = [sample.get('phase') for sample in row.get('samples', [])]
        if (phases.count('warmup') != self.expected['warmup'] or phases.count('timed') != self.expected['runs'] or
                len(phases) != self.expected['runs'] + self.expected['warmup']):
            raise ValueError('Source baseline sample counts differ')
        summarize_samples({'context_id': self.context['id'], 'engine_fingerprint': self.engine,
            'physical_access_context': self.context['physical_access_context'],
            'query_sha256': query_sha256(query['cypher']), 'samples': row['samples']}, self.context)
        self.record(query_id, {'status': 'reused', **evidence})
        provenance = {'policy': REFERENCE_POLICY, 'source_identity_sha256': fingerprint(self.identity),
                      'source_directory': str(self.source), **evidence}
        result = copy.deepcopy(raw)
        result['source_baseline_reference'] = provenance
        result['queries'][0]['id'] = query['id']
        result['queries'][0]['source_baseline_reference'] = provenance
        return result

    def record(self, query_id, value):
        if query_id in self.records and self.records[query_id] != value:
            raise ValueError('Source baseline evidence changed since previous use: ' + query_id)
        self.records[query_id] = value
        self.persist()
