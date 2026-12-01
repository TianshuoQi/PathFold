"""Storage identity must not erase independent reads of the same index."""
import copy
import re
import unittest
from collections import defaultdict

from myscripts.estimate_joint_index_plans import prepare_joint_jobs
from myscripts.index_native_materialization import native_realizations


def fixture():
    aggregate = dict(kind=5, binding='', name='COUNT', cypher='COUNT(*)',
                     type='INT64', children=[], distinct=False)
    candidate = dict(id='C', definition_key='C', kind=1, keys=['p'],
        nodes=[dict(binding='p', labels=['P']), dict(binding='m', labels=['M'])],
        columns=[dict(kind=1, structural_key='rows', type='INT64')], storage=dict(kind='vertex'),
        validation=dict(semantic_proof='rule_checked_under_declared_contracts', source_binding='passed'),
        source_query='MATCH (p:P)-[:R]->(m:M) RETURN p AS key_0, COUNT(*) AS value_0')
    pairs = [('a','x','r'), ('b','y','s'), ('c','z','t')]
    nodes = [dict(binding=binding,labels=[label]) for a,m,_ in pairs
             for binding,label in ((a,'P'),(m,'M'))]
    relationships = [dict(binding=edge,source=2*i,destination=2*i+1,types=['R'],directed=True,
                          recursive=False) for i,(_,_,edge) in enumerate(pairs)]
    part = dict(input_bindings=[], aggregates=[aggregate], nodes=nodes,relationships=relationships,
                clauses=[dict(nodes=list(range(6)),relationships=[0,1,2],optional=False,predicates=[])])
    reads = [dict(bindings={a:'p',m:'m',edge:'edge'},covered_relationships=[i],
                  columns=dict(rows=0),clause=0,optional=False) for i,(a,m,edge) in enumerate(pairs)]
    common = dict(scope='local', source='q/0/0', aliases={}, singleton_empty_input=True,
                  distinct=False, group_by=[], outputs=[aggregate], remaining_filters=[], query_part=part)
    uses = []
    for i in range(3):
        uses.append(dict(copy.deepcopy(common), definitions=['C'], candidate_ids=['C'], reads=[reads[i]],
            remaining_relationships=[j for j in range(3) if j != i],
            recoveries=[dict(rule='R2a',aggregate=aggregate,reads=[0],required_columns=['rows'])]))
    uses.append(dict(copy.deepcopy(common),definitions=['C']*3,candidate_ids=['C']*3,reads=reads,
        remaining_relationships=[],recoveries=[dict(rule='R7',aggregate=aggregate,reads=[0,1,2],
                                                  required_columns=['rows'])]))
    query = ('MATCH (a:P)-[r:R]->(x:M), (b:P)-[s:R]->(y:M), (c:P)-[t:R]->(z:M) '
             'RETURN COUNT(*) AS n')
    enumeration = dict(input=dict(queries=[dict(id='q',cypher=query)]), candidates=[candidate],
                       uses=uses,coverage=[dict(source='q/0/0')])
    native,accesses,_,rejected = native_realizations(enumeration,dict(P='id',M='id'))
    if rejected:
        raise ValueError(rejected)
    return native,accesses


class RepeatedIndexUsageGenerationTests(unittest.TestCase):
    def prepare(self, native, accesses):
        return prepare_joint_jobs(native, {c['id']: c for c in native['candidates']}, accesses,
            max_views=1,max_plans=100,max_combinations=100,
            baseline_plans={'baseline:q':dict(columns=[dict(name='n',type='INT64')])})

    def plans_by_input_usage(self, prepared):
        groups = defaultdict(list)
        job_ids = set()
        for plan in prepared['pending_plans']:
            # One stored object can be read several times. Neither physical
            # filter alternatives nor repeated reads add storage dependencies.
            self.assertEqual(plan['requires'], ['C-native'])
            self.assertEqual(plan['explicit_views'], ['C-native'])
            self.assertEqual(plan['query_use_candidate_ids'], ['C-native'])
            self.assertEqual(plan['dependency_ids'], [])
            self.assertEqual(plan['composition'], 'atomic_usage')
            self.assertEqual(len(plan['usage_ids']), 1)
            indices = tuple(plan['evidence']['use_indices'])
            self.assertEqual(len(indices), 1)
            self.assertEqual(len(plan['evidence']['components']), 1)
            job_ids.add(plan['evidence']['components'][0]['job_id'])
            stages = plan['evidence']['rewrites'][0]['rewrite']['stages']
            self.assertEqual(len(stages), 1)
            self.assertEqual(stages[0]['candidate_ids'],
                             ['C-native'] * plan['read_use_count'])
            self.assertIsNone(plan['baseline'])
            self.assertNotIn('cost', plan)
            groups[indices].append(plan)
        self.assertEqual(job_ids, {job['id'] for job in prepared['jobs']})
        return groups

    def assert_singleton_filter_variants(self, native, prepared, groups):
        jobs = {job['id']: job for job in prepared['jobs']}
        for index, owner in enumerate(('a', 'b', 'c')):
            plans = groups[(index,)]
            self.assertEqual(len(plans), 2)
            self.assertEqual(len({tuple(p['usage_ids']) for p in plans}), 1)
            by_mask = {}
            usage_plan_ids = set()
            for plan in plans:
                self.assertEqual(plan['read_use_count'], 1)
                physical = plan['evidence']['physical_filter_variant']
                self.assertEqual(physical['variant_count'], 2)
                self.assertFalse(physical['uses_costs'])
                usage_plan_ids.add(physical['usage_plan_id'])
                rewrite = plan['evidence']['rewrites'][0]['rewrite']
                presence = rewrite['zero_weight_presence_variant']
                self.assertEqual(presence['enumerated_subsets'], 2)
                self.assertEqual(presence['comparison'], '<> 0')
                self.assertFalse(presence['uses_costs'])
                self.assertEqual(presence['eligible_reads'], [dict(
                    source='q/0/0', read_index=0, candidate_id='C-native',
                    bindings=native['uses'][index]['reads'][0]['bindings'])])
                mask = presence['subset_mask']
                self.assertEqual(physical['ordinal'], mask)
                self.assertEqual(presence['retained_reads'],
                                 [dict(source='q/0/0', read_index=0)] if mask else [])
                self.assertNotIn(mask, by_mask)
                job = jobs[plan['evidence']['components'][0]['job_id']]
                by_mask[mask] = job['cypher']
                # Both physical variants still replace exactly one of the
                # three disjoint regions, preserving the other two source bags.
                self.assertEqual(job['cypher'].count(':`R`'), 2)
                self.assertEqual(job['cypher'].count(
                    'SUM(`' + owner + '`.`iv_C-native_v0`)'), 2)
            self.assertEqual(len(usage_plan_ids), 1)
            self.assertEqual(set(by_mask), {0, 1})
            guard = 'WHERE (`' + owner + '`.`iv_C-native_v0` <> 0)\n'
            self.assertNotIn('WHERE ', by_mask[0])
            self.assertEqual(by_mask[1].count(guard), 1)
            self.assertEqual(by_mask[1].replace(guard, ''), by_mask[0])

    def test_same_part_embeddings_and_atomic_three_reads_all_survive(self):
        native,accesses=fixture()
        prepared=self.prepare(native,accesses)
        groups = self.plans_by_input_usage(prepared)
        # Three singleton Usage atoms each have two proved filter variants;
        # the explicit three-read atom is retained once. Variant enumeration
        # is bounded to two COUNT factors, so it does not manufacture eight
        # subsets for this three-factor atom.
        self.assertEqual(set(groups), {(0,), (1,), (2,), (3,)})
        self.assert_singleton_filter_variants(native, prepared, groups)
        self.assertEqual(len(groups[(3,)]), 1)
        plan = groups[(3,)][0]
        self.assertEqual(plan['read_use_count'], 3)
        self.assertNotIn('physical_filter_variant', plan['evidence'])
        job=next(j for j in prepared['jobs'] if j['id']==plan['evidence']['components'][0]['job_id'])
        self.assertNotIn(':`R`',job['cypher'])
        guards = re.findall(r'`([abc])`\.`iv_C-native_v0` <> 0', job['cypher'])
        self.assertCountEqual(guards, ['a', 'b', 'c'])
        # Both occurrences of SUM (the NULL guard and its ELSE) must multiply
        # all three independently bound reads, not count one stored view once.
        product = ' * '.join('(`' + owner + '`.`iv_C-native_v0`)' for owner in ('a', 'b', 'c'))
        self.assertEqual(job['cypher'].count('SUM(' + product + ')'), 2)

    def test_python_does_not_invent_a_joint_proof_from_same_part_singletons(self):
        native,accesses=fixture()
        native['uses']=native['uses'][:3]
        prepared=self.prepare(native,accesses)
        groups = self.plans_by_input_usage(prepared)
        self.assertEqual(set(groups), {(0,), (1,), (2,)})
        self.assert_singleton_filter_variants(native, prepared, groups)
        self.assertTrue(all(p['read_use_count']==1 for p in prepared['pending_plans']))

    def test_repeated_read_proof_must_keep_source_occurrences_disjoint(self):
        native,accesses=fixture()
        native['uses']=[native['uses'][-1]]
        native['uses'][0]['reads'][1]['covered_relationships']=[0]
        prepared=self.prepare(native,accesses)
        self.assertEqual(prepared['pending_plans'],[])
        invalid=prepared['queries']['q']['invalid_input_uses']
        self.assertEqual(len(invalid),1)
        self.assertIn('overlapping read relationship identities',invalid[0]['reason'])


if __name__=='__main__':
    unittest.main()
