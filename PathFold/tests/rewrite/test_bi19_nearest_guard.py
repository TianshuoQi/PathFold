import os, unittest
from bi_fixture import BIIndexFixture
class BI19NearestGuard(unittest.TestCase):
 def test_sentinel_filter_ties_and_fallback(self):
  f=BIIndexFixture(methodName='runTest');f.setUp();self.addCleanup(f.doCleanups)
  for sql in ['CREATE NODE TABLE PERSON(id INT64,PRIMARY KEY(id))','CREATE NODE TABLE PLACE(id INT64,PRIMARY KEY(id))','CREATE REL TABLE KNOWS(FROM PERSON TO PERSON,w DOUBLE)','CREATE REL TABLE ISLOCATEDIN(FROM PERSON TO PLACE)','CREATE '+','.join(f'(:PERSON {{id:{i}}})' for i in range(1,7)),'CREATE '+','.join(f'(:PLACE {{id:{i}}})' for i in range(10,110))]:f.execute(sql)
  for person,city in [(1,10),(2,10),(3,20),(4,20),(5,20),(6,20)]:f.execute(f'MATCH(p:PERSON {{id:{person}}}),(c:PLACE {{id:{city}}}) CREATE(p)-[:ISLOCATEDIN]->(c)')
  for a,b,w in [(1,3,2),(1,4,2),(1,5,5),(2,3,3),(2,6,1e13),(3,4,0)]:f.execute(f'MATCH(a:PERSON {{id:{a}}}),(b:PERSON {{id:{b}}}) CREATE(a)-[:KNOWS {{w:{float(w)}}}]->(b)')
  query='''MATCH (person2:PERSON)-[:ISLOCATEDIN]->(city2:PLACE {id:10})
MATCH (person2)-[e:KNOWS* WSHORTEST(w)]-(person1:PERSON)-[:ISLOCATEDIN]->(city1:PLACE {id:20})
WITH person1.id AS person1Id, person2.id AS person2Id, cast(cost(e),'DOUBLE') AS totalWeight
WITH min(totalWeight) AS minWeight,collect([cast(person1Id,'DOUBLE'),cast(person2Id,'DOUBLE'),totalWeight]) AS results
UNWIND results AS result
WITH cast(result[0],'INT64') AS person1Id,cast(result[1],'INT64') AS person2Id,result[2] AS totalWeight,minWeight
WHERE FILTER
RETURN person1Id,person2Id,totalWeight ORDER BY person1Id,person2Id'''
  def check(condition,optimized,expected=None):
   os.environ['NEUG_DISABLE_BI19_NEAREST_TARGET']='1';reference,_=f.execute(query.replace('FILTER',condition)+' // disabled',rewrite=False)
   os.environ.pop('NEUG_DISABLE_BI19_NEAREST_TARGET',None);actual,log=f.execute(query.replace('FILTER',condition)+' // enabled',rewrite=False)
   self.assertEqual(actual,reference)
   if expected is not None:self.assertEqual(actual,expected)
   self.assertEqual('stop after all nearest equal-cost targets are settled' in log,optimized,log[-5000:])
  check('totalWeight = minWeight AND minWeight < 10000000000000.0',True,[[3,1,2.0],[4,1,2.0]])
  check('minWeight < 10000000000000.0 AND minWeight = totalWeight',True)
  check('totalWeight = minWeight OR totalWeight > 4.0',False)
  f.execute('MATCH()-[r:KNOWS]->() SET r.w=10000000000000.0')
  check('totalWeight = minWeight AND minWeight < 10000000000000.0',True,[])
  f.execute('MATCH()-[r:KNOWS]->() DELETE r')
  check('totalWeight = minWeight AND minWeight < 10000000000000.0',True,[])
