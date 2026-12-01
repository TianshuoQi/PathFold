"""Build one emitted candidate once, then reuse it across changing parameters."""
import copy
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from myscripts.enumerate_bi_history import cypher_tokens, instantiate_query
from myscripts.rewrite_index_query import render_query


ROOT = Path(__file__).resolve().parents[2]
ENGINE = ROOT / 'build/examples/cpp/enumerate_bi_history'
RUNNER = ROOT / 'build/tests/unittest/index_rewrite_fixture_runner'


@unittest.skipUnless(ENGINE.is_file() and RUNNER.is_file(), 'Build enumeration and execution fixture runner')
class ParameterIndependentExecutionTests(unittest.TestCase):
    def test_full_person_city_country_view_reuses_runtime_person_key_across_query_boundaries(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)

            def invoke(engine, name, job):
                ip, op = folder / (name + '-input.json'), folder / (name + '-output.json')
                ip.write_text(json.dumps(job))
                run = subprocess.run([str(engine), str(ip), str(op)], capture_output=True, text=True, timeout=60)
                self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
                return json.loads(op.read_text())

            queries = {
                'inline': 'MATCH (p:PERSON {id:$personId})-[:ISLOCATEDIN]->(city:PLACE)-[:ISPARTOF]->(country:PLACE) RETURN p.id,country.name ORDER BY p.id',
                'where': 'MATCH (p:PERSON)-[:ISLOCATEDIN]->(city:PLACE)-[:ISPARTOF]->(country:PLACE) WHERE p.id=$personId RETURN p.id,country.name ORDER BY p.id',
                'upstream': 'MATCH (p:PERSON {id:$personId}) WITH p MATCH (p)-[:ISLOCATEDIN]->(city:PLACE)-[:ISPARTOF]->(country:PLACE) RETURN p.id,country.name ORDER BY p.id',
            }
            job = json.loads((ROOT / 'examples/cpp/query_templates/ldbc-bi/enumeration/coverage-config.json').read_text())
            job['schema'] = str(ROOT / 'tests/resources/ldbc/configs/graph-bi.yaml')
            job['limits'].update({'views': 1, 'prefixes': False})
            job['queries'] = [{'id': name, 'cypher': text, 'parameter_types': {'personId': 'INT64'}}
                              for name, text in queries.items()]
            result = invoke(ENGINE, 'enumerate', job)
            candidate = next(c for c in result['candidates']
                             if len(c['keys']) == 1 and len(c['columns']) == 1
                             and c['columns'][0]['type'] == 'STRING'
                             and next(n for n in c['nodes'] if n['binding'] == c['keys'][0])['labels'] == ['PERSON']
                             and 'ISPARTOF' in c['source_query'] and 'ISLOCATEDIN' in c['source_query'])
            candidate['id'] = 'person_country'
            self.assertFalse(candidate['predicates'])
            self.assertFalse(any(kind == 'parameter' for kind, token in cypher_tokens(candidate['source_query'])))
            rewritten = {}
            for original_use in result['uses']:
                if original_use['definitions'] != [candidate['definition_key']]:
                    continue
                owner = original_use['source'].rsplit('/', 2)[0]
                use = {**original_use, 'candidate_ids': [candidate['id']],
                       'query_part': result['query_parts'][original_use['query_part_ref']]}
                access = {candidate['id']: {'row_label': 'PERSON_COUNTRY',
                          'key_relationship_types': ['LOOKUP_PERSON'], 'value_properties': ['country_name']}}
                rendered = render_query(queries[owner], [use], access, {candidate['id']: candidate})
                if rendered['status'] == 'rewritten':
                    rewritten[owner] = rendered['cypher']
            self.assertEqual(set(rewritten), set(queries))
            commands = [
                'CREATE NODE TABLE PERSON(id INT64,PRIMARY KEY(id))',
                'CREATE NODE TABLE COMMENT(id INT64,PRIMARY KEY(id))',
                'CREATE NODE TABLE POST(id INT64,PRIMARY KEY(id))',
                'CREATE NODE TABLE PLACE(id INT64,name STRING,PRIMARY KEY(id))',
                'CREATE REL TABLE ISLOCATEDIN(FROM PERSON TO PLACE,FROM COMMENT TO PLACE,FROM POST TO PLACE)',
                'CREATE REL TABLE ISPARTOF(FROM PLACE TO PLACE)',
                "CREATE (:PLACE {id:1,name:'China'}),(:PLACE {id:2,name:'Germany'}),"
                "(:PLACE {id:11,name:'city1'}),(:PLACE {id:12,name:'city2'}),(:PLACE {id:13,name:'orphan'})",
                'MATCH (c:PLACE),(n:PLACE) WHERE c.id=11 AND n.id=1 CREATE (c)-[:ISPARTOF]->(n)',
                'MATCH (c:PLACE),(n:PLACE) WHERE c.id=12 AND n.id=2 CREATE (c)-[:ISPARTOF]->(n)',
            ]
            for person in range(122):
                commands.append(f'CREATE (:PERSON {{id:{person}}})')
                if person != 120:  # A real person with no location must stay absent.
                    city = 13 if person == 121 else 11 + person % 2
                    commands.append(f'MATCH (p:PERSON),(c:PLACE) WHERE p.id={person} AND c.id={city} CREATE (p)-[:ISLOCATEDIN]->(c)')
            source = invoke(RUNNER, 'source', {'commands': commands, 'queries': [
                {'id': 'source', 'cypher': candidate['source_query']}]})['queries'][0]
            self.assertTrue(source['ok'], source)
            self.assertEqual(len(source['rows']), 120)
            self.assertEqual({json.loads(key)['id'] for key, value in source['rows']}, set(range(120)))
            commands.extend([
                'CREATE NODE TABLE PERSON_COUNTRY(id INT64,country_name STRING,PRIMARY KEY(id))',
                'CREATE REL TABLE LOOKUP_PERSON(FROM PERSON_COUNTRY TO PERSON)',
            ])
            for key, value in source['rows']:
                person = json.loads(key)['id']
                commands.extend([
                    f'CREATE (:PERSON_COUNTRY {{id:{person},country_name:{json.dumps(value)}}})',
                    f'MATCH (r:PERSON_COUNTRY),(p:PERSON) WHERE r.id={person} AND p.id={person} CREATE (r)-[:LOOKUP_PERSON]->(p)',
                ])
            executions = []
            spec = {'parameter_types': {'personId': 'INT64'}, 'substitutions': []}
            # 120 matching IDs, a person without a city, a city without a country,
            # and a missing person. Build commands run once before all reads.
            for person in range(123):
                for name, original in queries.items():
                    for mode, text in (('baseline', original), ('indexed', rewritten[name])):
                        concrete, _ = instantiate_query(text, spec, {'personId': person}, name, specialize=True)
                        executions.append({'id': f'{person}-{name}-{mode}', 'cypher': concrete})
            actual = invoke(RUNNER, 'reuse', {'commands': commands, 'queries': executions})['queries']
            self.assertTrue(all(r['ok'] for r in actual), [r for r in actual if not r['ok']])
            rows = {r['id']: r['rows'] for r in actual}
            for person in range(123):
                expected = [[person, ('China', 'Germany')[person % 2]]] if person < 120 else []
                for name in queries:
                    self.assertEqual(rows[f'{person}-{name}-baseline'], expected)
                    self.assertEqual(rows[f'{person}-{name}-indexed'], expected)

    def test_one_materialization_answers_120_country_values_and_missing_value(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)

            def invoke(engine, name, job):
                ip, op = folder / (name + '-input.json'), folder / (name + '-output.json')
                ip.write_text(json.dumps(job))
                run = subprocess.run([str(engine), str(ip), str(op)], capture_output=True, text=True, timeout=60)
                self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
                return json.loads(op.read_text())

            query = ('MATCH (p:PERSON)-[:ISLOCATEDIN]->(city:PLACE)-[:ISPARTOF]->(country:PLACE) '
                     'WHERE country.name=$country RETURN p.id ORDER BY p.id')
            job = json.loads((ROOT / 'examples/cpp/query_templates/ldbc-bi/enumeration/coverage-config.json').read_text())
            job['schema'] = str(ROOT / 'tests/resources/ldbc/configs/graph-bi.yaml')
            job['limits'].update({'views': 1, 'prefixes': False})
            job['queries'] = [{'id': 'country_query', 'cypher': query, 'parameter_types': {'country': 'STRING'}}]
            result = invoke(ENGINE, 'enumerate', job)
            selected = None
            for candidate in result['candidates']:
                if (len(candidate['keys']) != 1 or len(candidate['columns']) != 1 or
                        candidate['columns'][0]['type'] != 'STRING' or
                        'ISPARTOF' not in candidate['source_query'] or 'ISLOCATEDIN' in candidate['source_query']):
                    continue
                candidate['id'] = 'country_lookup'
                for original_use in result['uses']:
                    if original_use['definitions'] != [candidate['definition_key']]:
                        continue
                    use = copy.deepcopy(original_use)
                    use['candidate_ids'] = [candidate['id']]
                    use['query_part'] = result['query_parts'][use['query_part_ref']]
                    access = {candidate['id']: {'row_label': 'COUNTRY_LOOKUP',
                              'key_relationship_types': ['LOOKUP_CITY'], 'value_properties': ['country_name']}}
                    rendered = render_query(query, [use], access, {candidate['id']: candidate})
                    if rendered['status'] == 'rewritten':
                        selected = candidate, rendered['cypher']
                        break
                if selected:
                    break
            self.assertIsNotNone(selected)
            candidate, rewritten = selected
            self.assertFalse(any(kind == 'parameter' for kind, token in cypher_tokens(candidate['source_query'])))
            self.assertTrue(any(kind == 'parameter' for kind, token in cypher_tokens(rewritten)))
            commands = [
                'CREATE NODE TABLE PERSON(id INT64,PRIMARY KEY(id))',
                'CREATE NODE TABLE COMMENT(id INT64,PRIMARY KEY(id))',
                'CREATE NODE TABLE POST(id INT64,PRIMARY KEY(id))',
                'CREATE NODE TABLE PLACE(id INT64,name STRING,PRIMARY KEY(id))',
                'CREATE REL TABLE ISLOCATEDIN(FROM PERSON TO PLACE,FROM COMMENT TO PLACE,FROM POST TO PLACE)',
                'CREATE REL TABLE ISPARTOF(FROM PLACE TO PLACE)',
            ]
            countries = ['China', 'Germany', "O'Neill", '$country'] + [f'Country_{i}' for i in range(116)]
            for i, name in enumerate(countries):
                commands.extend([
                    f'CREATE (:PLACE {{id:{i},name:{json.dumps(name)}}})',
                    f'CREATE (:PLACE {{id:{1000+i},name:"city_{i}"}})',
                    f'CREATE (:PERSON {{id:{i}}})',
                    f'MATCH (c:PLACE),(n:PLACE) WHERE c.id={1000+i} AND n.id={i} CREATE (c)-[:ISPARTOF]->(n)',
                    f'MATCH (p:PERSON),(c:PLACE) WHERE p.id={i} AND c.id={1000+i} CREATE (p)-[:ISLOCATEDIN]->(c)',
                ])
            source = invoke(RUNNER, 'source', {'commands': commands, 'queries': [
                {'id': 'source', 'cypher': candidate['source_query']}]})['queries'][0]
            self.assertTrue(source['ok'], source)
            self.assertEqual(len(source['rows']), 120)
            commands.extend([
                'CREATE NODE TABLE COUNTRY_LOOKUP(id INT64,country_name STRING,PRIMARY KEY(id))',
                'CREATE REL TABLE LOOKUP_CITY(FROM COUNTRY_LOOKUP TO PLACE)',
            ])
            for i, (key, value) in enumerate(source['rows']):
                city = json.loads(key)['id']
                commands.extend([
                    f'CREATE (:COUNTRY_LOOKUP {{id:{i},country_name:{json.dumps(value)}}})',
                    f'MATCH (r:COUNTRY_LOOKUP),(c:PLACE) WHERE r.id={i} AND c.id={city} CREATE (r)-[:LOOKUP_CITY]->(c)',
                ])
            # Parameter binding occurs only for execution, after materialization.
            # Neither the candidate nor its stored rows change between queries.
            queries = []
            spec = {'parameter_types': {'country': 'STRING'}, 'substitutions': []}
            for i, name in enumerate(countries + ['absent_country']):
                for label, text in (('baseline', query), ('indexed', rewritten)):
                    cypher, _ = instantiate_query(text, spec, {'country': name}, label, specialize=True)
                    queries.append({'id': f'{i}-{label}', 'cypher': cypher})
            actual = invoke(RUNNER, 'reuse', {'commands': commands, 'queries': queries})['queries']
            self.assertTrue(all(r['ok'] for r in actual), [r for r in actual if not r['ok']])
            rows = {r['id']: r['rows'] for r in actual}
            for i in range(121):
                self.assertEqual(rows[f'{i}-baseline'], [[i]] if i < 120 else [])
                self.assertEqual(rows[f'{i}-indexed'], rows[f'{i}-baseline'])


if __name__ == '__main__':
    unittest.main()
