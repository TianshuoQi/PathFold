import copy
import unittest

from selection.count_graph_semantics import CountSourceError, exact_graph_isomorphism
from selection.lsqb_count_semantics import NativeVerifier, parse_source, validate
from selection.tests.test_count_graph_semantics import carrier, change_fill


class NativeCountProofTest(unittest.TestCase):
    keys = {'Gene': ('GeneId',), 'Disease': ('DiseaseId',)}

    def native(self):
        candidate, build = carrier()
        change_fill(build, '`n0`.`id`', '`n0`.`GeneId`')
        change_fill(build, '`n1`.`id`', '`n1`.`DiseaseId`')
        candidate['storage']['scalar_types'] = ['BOOL','INT64','STRING']
        return candidate, build

    def test_actual_schema_keys_and_storage_capabilities(self):
        candidate, build = self.native()
        checked = validate(candidate, build, self.keys)
        self.assertEqual(checked['primary_key_by_label'], {'Gene':'GeneId','Disease':'DiseaseId'})
        self.assertEqual(checked['fill'], build['commands'][-1])
        self.assertNotIn('primary_key', checked)

    def test_wrong_property_order_composite_keys_and_type_fail_closed(self):
        for alteration in ('wrong_property','swapped','composite','wrong_type'):
            with self.subTest(alteration=alteration):
                candidate, build = self.native()
                keys = self.keys
                if alteration == 'wrong_property':
                    change_fill(build, 'GeneId', 'name')
                elif alteration == 'swapped':
                    change_fill(build, '`n0`.`GeneId`, `n1`.`DiseaseId`', '`n1`.`DiseaseId`, `n0`.`GeneId`')
                elif alteration == 'composite':
                    keys = {**keys,'Gene':('GeneId','extra')}
                else:
                    build['branches'][0]['ddl'][0] = build['branches'][0]['ddl'][0].replace('INT64','DOUBLE')
                    build['commands'][0] = build['branches'][0]['ddl'][0]
                with self.assertRaises(CountSourceError):
                    validate(candidate, build, keys)

    def test_comma_patterns_keep_parallel_occurrences_and_complete_suffix(self):
        body = 'MATCH (a:Gene)-[r:R]->(b:Disease), (a:Gene)-[s:R]->(b:Disease) RETURN a, b, COUNT(*)'
        graph, _ = parse_source(body)
        self.assertEqual(len(graph['edges']),2)
        self.assertEqual({e['uid'] for e in graph['edges']},{'r','s'})
        for changed in (body.replace('[s:R]','[r:R]'),body+' LIMIT 1',body.replace('COUNT(*)','COUNT(DISTINCT a)'),
                        body.replace(' RETURN',' WHERE a.GeneId = 1 RETURN')):
            with self.assertRaises(CountSourceError):parse_source(changed)

    def test_complete_comma_fill_matches_source(self):
        candidate, build = self.native()
        first='MATCH (`n0`:`Gene`)-[`e0`:`R`]-(`n1`:`Disease`)'
        both=first+', (`n0`:`Gene`)-[`e1`:`S`]->(`n1`:`Disease`)'
        candidate['source_query']=candidate['source_query'].replace(first,both)
        change_fill(build,first,both)
        self.assertEqual(len(validate(candidate,build,self.keys)['edges']),2)
        change_fill(build,'`e1`:`S`','`e1`:`T`')
        with self.assertRaises(CountSourceError):validate(candidate,build,self.keys)

    def test_bag_identity_projection_rejects_distinct_and_key_properties(self):
        candidate, build = carrier()
        candidate.update(kind=0,columns=[])
        candidate['source_query']=candidate['source_query'].replace(', COUNT(*) AS value_0','')
        branch=build['branches'][0]
        branch.update(value_columns=[],endpoint_encoding='typed_internal_graph_keys')
        branch['ddl'][0]=branch['ddl'][0].replace(', `count_gd` INT64','')
        branch['fill']=branch['fill'].replace('`n0`.`id`, `n1`.`id`, COUNT(*)','`n0`, `n1`')
        build['commands']=branch['ddl']+[branch['fill']]
        self.assertEqual(validate(candidate,build,self.keys)['storage_kind'],'bag_edge')
        for before,after in [('RETURN `n0`','RETURN DISTINCT `n0`'),('RETURN `n0`','RETURN `n0`.`GeneId`')]:
            bad=copy.deepcopy(build);change_fill(bad,before,after)
            with self.assertRaises(CountSourceError):validate(candidate,bad,self.keys)

    def test_repeated_carrier_scans_have_independent_internal_bindings(self):
        definition=dict(id='bag',table='B',storage_kind='bag_edge',keys=['a','c'],
            nodes={'a':('A',),'b':('M',),'c':('C',)},edges=[
                dict(uid='r',src='a',dst='b',types=('R',),directed=True),
                dict(uid='s',src='b',dst='c',types=('S',),directed=True)])
        schema={'schema':{'edge_types':[
            dict(type_name='R',vertex_type_pair_relations=[dict(source_vertex='A',destination_vertex='M')]),
            dict(type_name='S',vertex_type_pair_relations=[dict(source_vertex='M',destination_vertex='C')])]}}
        verifier=NativeVerifier({'bag':definition},schema)
        state=dict(graph=dict(nodes={'x':('A',),'z':('C',)},edges=[
            dict(uid=u,src='x',dst='z',types=('B',),directed=True) for u in ('first','second')]),
            aggregate=dict(factors=[],empty_zero='COUNT_star'),predicates=[])
        graph, proof=verifier.expand(state)
        self.assertEqual(len(graph['nodes']),4)
        self.assertEqual(len(graph['edges']),4)
        self.assertEqual(len(proof['bag_expansions']),2)
        self.assertNotEqual(proof['bag_expansions'][0]['bindings']['b'],proof['bag_expansions'][1]['bindings']['b'])
        bad=copy.deepcopy(graph)
        a,b=[n for n in graph['nodes'] if n.startswith('@bag:')]
        for edge in bad['edges']:
            if edge['src']==b:edge['src']=a
            if edge['dst']==b:edge['dst']=a
        del bad['nodes'][b]
        self.assertIsNone(exact_graph_isomorphism(graph,bad))

    def test_boolean_presence_needs_zero_or_one_source_row(self):
        candidate,build=carrier('vertex')
        candidate.update(kind=0,columns=[])
        candidate['source_query']=candidate['source_query'].replace(', COUNT(*) AS value_0','').replace(']-(',']->(')
        branch=build['branches'][0]
        branch.update(value_columns=[],presence_column='count_gd',presence_count_column=None)
        branch['ddl'][0]=branch['ddl'][0].replace('INT64 DEFAULT 0','BOOL DEFAULT false')
        branch['fill']=branch['fill'].replace('COUNT(*)','true').replace(']-(',']->(').replace('`n0`.`id`','`n0`.`GeneId`')
        build['commands']=branch['ddl']+[branch['fill']]
        schema={'schema':{'edge_types':[dict(type_name='R',vertex_type_pair_relations=[
            dict(source_vertex='Gene',destination_vertex='Disease',relation='MANY_TO_ONE')])]}}
        checked=validate(candidate,build,self.keys,schema)
        self.assertEqual(checked['storage_kind'],'presence')
        self.assertEqual(checked['at_most_one_source_row_evidence'][0]['schema_multiplicity'],'MANY_TO_ONE')
        # With two matching rows, true preserves existence but loses COUNT=2.
        # The same definition must therefore fail without the multiplicity premise.
        with self.assertRaises(CountSourceError):validate(candidate,build,self.keys)
        wrong=copy.deepcopy(schema)
        wrong['schema']['edge_types'][0]['vertex_type_pair_relations'][0]['relation']='MANY_TO_MANY'
        with self.assertRaises(CountSourceError):validate(candidate,build,self.keys,wrong)
        wrong_build=copy.deepcopy(build)
        wrong_build['branches'][0]['ddl'][0]=wrong_build['branches'][0]['ddl'][0].replace('DEFAULT false','DEFAULT true')
        wrong_build['commands'][0]=wrong_build['branches'][0]['ddl'][0]
        with self.assertRaises(CountSourceError):validate(candidate,wrong_build,self.keys,schema)


if __name__ == '__main__':unittest.main()
