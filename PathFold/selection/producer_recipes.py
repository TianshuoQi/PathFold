"""Generate proved complete SET alternatives without choosing them by cost.

Every alternative retains the original command text and its actual update.
The engine enumerates semantic recipes, then independently replays each one.
Only proof metadata is consumed here; selection costs are collected later.
"""
import copy
import hashlib
import itertools
import os
from pathlib import Path
import subprocess

from .select import digest, save


VERSION = 'original_terminal_set_read_prefix_recipes_v1'


def sha_text(value):
    return hashlib.sha256(value.encode()).hexdigest()


def catalog_owners(builds, definitions):
    """Attribute real binder entries using their typed destination columns."""
    owners = {}
    for definition in definitions:
        name = definition.get('index_name')
        source = definition.get('source_query')
        columns = definition.get('target_columns')
        if (not isinstance(name, str) or not name or name in owners
                or not isinstance(source, str) or not source
                or definition.get('source_query_sha256') != sha_text(source)
                or not isinstance(columns, list)
                or any(not isinstance(column, str) or not column for column in columns)
                or len(set(columns)) != len(columns)):
            raise ValueError('Malformed or duplicate registered FILL definition')
        matches = []
        for cid, build in builds.items():
            for branch in build.get('branches', []):
                public = list(branch['value_columns'])
                if branch.get('presence_column') is not None:
                    public.append(branch['presence_column'])
                if (branch['target'] == definition.get('target_table')
                        and [column for column in columns if column in public] == public
                        and all(column in public or column.startswith('__neug_fill_state_')
                                for column in columns)):
                    matches.append(cid)
        if len(matches) != 1:
            raise ValueError('Registered FILL must identify exactly one native branch: ' + name)
        owners[name] = dict(candidate_id=matches[0], definition=copy.deepcopy(definition))
    return owners


def validate_recipe_proof(job, row, *, expected=None):
    """Require an immutable, typed full-SET proof rather than a SELECT price."""
    recipe = job.get('index_rewrite_recipe')
    proof = row.get('property_update_read_prefix_proof')
    if (not isinstance(recipe, list) or len(recipe) != 1
            or not isinstance(recipe[0], str) or not recipe[0].startswith('terminal-set/')
            or row.get('index_rewrite_recipe') != recipe
            or row.get('index_rewrite_recipe_discovery') is not False
            or not isinstance(proof, dict) or proof.get('version') != 1
            or proof.get('recipe') != recipe[0]
            or proof.get('original_command_sha256') != sha_text(job['cypher'])
            or proof.get('original_command_sha256') != job.get('online_producer_sha256')
            or proof.get('query_branch') != 0 or proof.get('set_items') != 1
            or proof.get('set_operator_count') != 1
            or proof.get('catalog_maintenance_independent') is not True
            or proof.get('target_kind') != 'REL'
            or proof.get('identity_rule') != 'same_physical_relationship_one_write_per_group'
            or proof.get('multiplicity_rule') not in
                ('distinct_endpoint_seed', 'integer_extrema_duplicate_invariance')):
        raise ValueError('Complete original SET lacks its explicit read-prefix proof: ' + job['id'])
    for key in ('target_table', 'target_property', 'target_value_type', 'target_binding',
                'value_structural_key', 'source_query', 'index_name'):
        if not isinstance(proof.get(key), str) or not proof[key]:
            raise ValueError('SET proof lacks typed source/target identity: ' + key)
    for key in ('target_table_id', 'target_column_id', 'set_local_work'):
        if type(proof.get(key)) is not int or proof[key] < 0:
            raise ValueError('SET proof lacks a finite integer target/work field: ' + key)
    if (proof.get('used_native_entries') != [proof['index_name']]
            or proof.get('source_query_sha256') != sha_text(proof['source_query'])
            or row.get('original_command_sha256') != proof['original_command_sha256']):
        raise ValueError('SET recipe source, command, or native entry identity changed')
    if expected is not None and proof != expected:
        raise ValueError('Independently replayed SET proof differs from generation')
    return copy.deepcopy(proof)


def discover(prepared, builds, schema, statistics, engine, folder, *, timeout=600):
    """Enumerate every supported proof, without applying a cost-based choice."""
    from .generated_costs import catalog_fills, batch_costs, read
    from myscripts.index_cost_preparation import cost_job
    folder = Path(folder)
    if folder.exists():
        raise ValueError('Use a fresh SET recipe generation directory')
    folder.mkdir(parents=True)
    fills = catalog_fills(builds)
    originals = prepared.get('online_producer_jobs', [])
    environment = {**os.environ, 'NEUG_DISABLE_INDEX_REWRITE': '1', 'NEUG_CARDINALITY_ESTIMATOR': 'selection'}
    environment.pop('NEUG_INDEX_REWRITE_ALLOW_TARGETS', None)
    engine = Path(engine).resolve()
    if (engine.parent / 'libneug.so').is_file():
        environment['LD_LIBRARY_PATH'] = str(engine.parent)

    def run(stem, jobs):
        request = dict(schema=str(Path(schema).resolve()), stats_path=str(Path(statistics).resolve()),
                       catalog_fills=fills, queries=jobs, checkpoint_every=64,
                       include_statistics_output=False)
        save(folder / (stem + '-input.json'), request)
        with (folder / (stem + '.log')).open('w') as log:
            subprocess.run([str(engine), str(folder / (stem + '-input.json')),
                            str(folder / (stem + '-output.json'))],
                           env=environment, stdout=log, stderr=subprocess.STDOUT,
                           check=True, timeout=timeout)
        raw = read(folder / (stem + '-output.json'))
        # This validates the same metadata-only complete-SET contract as the
        # later independent pricing pass. Its returned costs are discarded.
        batch_costs(jobs, raw, fills=fills)
        return raw

    jobs = [cost_job(dict(job, wire_columns=True, discover_index_rewrite_recipes=True))
            for job in originals]
    raw = run('discover', jobs)
    owners = catalog_owners(builds, raw.get('registered_catalog_definitions', []))
    if set(owners) != set(raw['registered_catalog_entries']):
        raise ValueError('SET discovery lacks exact registered native definitions')
    original_by_id = {job['id']: job for job in originals}
    replay_jobs = []
    for row in raw['queries']:
        choices = row.get('index_rewrite_recipe_choices')
        original = original_by_id[row['id']]
        if (row.get('index_rewrite_recipe_discovery') is not True
                or row.get('original_command_sha256') != sha_text(original['cypher'])
                or not isinstance(choices, list) or len(choices) != len(set(choices))
                or any(not isinstance(choice, str) or not choice.startswith('terminal-set/')
                       for choice in choices)
                or row.get('property_update_read_prefix_proof')):
            raise ValueError('SET discovery must enumerate unapplied semantic choices')
        for choice in sorted(choices):
            replay_jobs.append(dict(original, id='online-recipe-' + digest([original['id'], choice]),
                index_rewrite_recipe=[choice], online_producer_original_job_id=original['id']))
    recipes = []
    if replay_jobs:
        raw_replays = run('replay', [cost_job(dict(job, wire_columns=True)) for job in replay_jobs])
        if raw_replays.get('registered_catalog_definitions') != raw.get('registered_catalog_definitions'):
            raise ValueError('SET generation catalog changed between discovery and replay')
        replay_by_id = {row['id']: row for row in raw_replays['queries']}
        for job in replay_jobs:
            proof = validate_recipe_proof(job, replay_by_id[job['id']])
            owner = owners[proof['index_name']]
            definition = owner['definition']
            if any(proof[field] != definition[field] for field in ('source_query', 'source_query_sha256')):
                raise ValueError('Replayed SET source does not match its registered FILL')
            recipes.append(dict(job=job, requires=[owner['candidate_id']], proof=proof))
    result = dict(version=VERSION, recipes=recipes, complete_for_supported_grammar=True,
        original_command_jobs=len(originals), semantic_recipe_count=len(recipes),
        cost_based_choices=0, prices_consumed=False, executes_queries=False, executes_fills=False,
        catalog_fills_sha256=digest(fills))
    save(folder / 'recipes.json', result)
    return result


def compose(prepared, enumeration, discovered):
    """Compose full SET jobs with full consumers; charge every command once."""
    if (discovered.get('version') != VERSION or discovered.get('prices_consumed') is not False
            or discovered.get('complete_for_supported_grammar') is not True):
        raise ValueError('Complete cost-independent SET recipe generation is required')
    result = copy.deepcopy(prepared)
    candidates = {candidate['id']: candidate for candidate in enumeration['candidates']}
    originals = {job['id']: job for job in result.get('online_producer_jobs', [])}
    by_original, recipes_by_id = {}, {}
    for recipe in discovered['recipes']:
        job, required, proof = recipe['job'], recipe['requires'], recipe['proof']
        original_id = job['online_producer_original_job_id']
        original = originals.get(original_id)
        if (original is None or job['id'] in recipes_by_id or len(required) != 1
                or not set(required) <= set(candidates)
                or any(job.get(key) != original.get(key) for key in
                       ('cypher', 'parameter_types', 'allow_property_updates', 'online_producer_sha256'))):
            raise ValueError('SET alternative changed its command or candidate identity')
        recipes_by_id[job['id']] = recipe
        by_original.setdefault(original_id, []).append(recipe)
        result['jobs'].append(dict(job, online_producer_recipe_proof=copy.deepcopy(proof),
                                   online_producer_requires=list(required)))
        result['job_records'][job['id']] = dict(baseline_job_id=original_id,
            requires=list(required), online_producer_recipe_version=VERSION)

    def closure(required):
        required = set(required)
        pending = list(required)
        while pending:
            cid = pending.pop()
            if cid not in candidates:
                raise ValueError('Unknown dependency of SET recipe candidate: ' + cid)
            for dependency in candidates[cid].get('requires', []):
                if dependency not in required:
                    required.add(dependency)
                    pending.append(dependency)
        return required

    max_views = result['limits']['max_views']
    max_plans = result['limits']['max_plans']
    max_combinations = result['limits']['max_combinations']
    reports = {}
    for qid, baseline in result.get('baseline_components', {}).items():
        existing = [plan for plan in prepared['pending_plans'] if plan['query_id'] == qid]
        alternatives = [[None] + sorted(by_original.get(component['job_id'], []),
                                        key=lambda recipe: recipe['job']['id']) for component in baseline[:-1]]
        consumers = [None] + existing
        examined, admitted, omitted, bounded = 0, [], 0, False
        identities = {plan['id'] for plan in existing}
        # product() caches its input iterables.  Keep the inner product lazy so
        # the combination limit also bounds work for many original SETs.
        combinations = ((consumer, producers) for consumer in consumers
                        for producers in itertools.product(*alternatives))
        for consumer, producers in combinations:
            if not any(producers):
                continue
            examined += 1
            if examined > max_combinations:
                bounded = True
                break
            components = copy.deepcopy(baseline)
            direct = set(consumer.get('explicit_views', consumer['requires'])) if consumer else set()
            required = set(consumer['requires']) if consumer else set()
            producer_evidence = []
            for index, recipe in enumerate(producers):
                if recipe is None:
                    continue
                components[index]['job_id'] = recipe['job']['id']
                required.update(recipe['requires'])
                direct.update(recipe['requires'])
                producer_evidence.append(dict(owner=qid, ordinal=components[index]['ordinal'],
                    command_id=components[index]['command_id'], job_id=recipe['job']['id'],
                    rewrite=dict(version=VERSION, recipe=recipe['job']['index_rewrite_recipe'],
                                 proof=copy.deepcopy(recipe['proof']))))
            if consumer:
                components[-1] = copy.deepcopy(consumer['evidence']['components'][-1])
            required = closure(required)
            if (len(required) > max_views or any(len(required & set(group)) > 1
                    for group in enumeration.get('conflicts', []))):
                continue
            identifier = 'online-joint-' + digest([qid, components])
            if identifier in identities:
                continue
            identities.add(identifier)
            evidence = copy.deepcopy(consumer['evidence']) if consumer else dict(use_indices=[])
            evidence.update(components=components, retained_online_request=result['retained_online_version'],
                original_set_producers_retained_once=True, maintenance_check_pending=True,
                online_producer_recipe_version=VERSION, producer_rewrites=producer_evidence,
                cost_method='sum of complete original-command SET recipes and complete consumer')
            plan = dict(id=identifier, query_id=qid, requires=sorted(required), explicit_views=sorted(direct),
                read_use_count=(consumer.get('read_use_count', 0) if consumer else 0) + len(producer_evidence),
                cost_scope='whole_query_pipeline', semantic_check='passed', status='pending',
                job_id=identifier, baseline=None, evidence=evidence,
                provenance='Engine-checked complete SET read-prefix proof; unchanged original command and ordered handoff')
            if len(existing) + len(admitted) < max_plans:
                admitted.append(plan)
            else:
                omitted += 1
        result['pending_plans'].extend(admitted)
        reports[qid] = dict(examined=examined, added_plans=len(admitted), omitted_plans=omitted,
            generation_complete=not (bounded or omitted), truncated=bounded or bool(omitted),
            truncation_reasons=(['max_combinations_set_recipes'] if bounded else []) +
                               (['max_plans_set_recipes'] if omitted else []))
        generation = result['queries'][qid]
        generation['counts']['complete_set_recipe_plans'] = len(admitted)
        generation['pending_count'] = len(existing) + len(admitted)
        if bounded or omitted:
            generation.update(generation_complete=False, truncated=True)
            generation['truncation_reasons'].extend(reports[qid]['truncation_reasons'])
    used = {component['job_id'] for plan in result['pending_plans']
            for component in plan['evidence']['components'] if 'job_id' in component}
    result['jobs'] = [job for job in result['jobs'] if job['id'] in used]
    result['job_records'] = {jid: record for jid, record in result['job_records'].items() if jid in used}
    result['online_producer_recipe_version'] = VERSION
    result['online_producer_recipe_generation'] = dict(queries=reports,
        semantic_recipe_count=len(discovered['recipes']), prices_consumed=False,
        catalog_fills_sha256=discovered['catalog_fills_sha256'])
    return result
