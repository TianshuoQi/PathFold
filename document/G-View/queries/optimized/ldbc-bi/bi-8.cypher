MATCH(p:Person)
OPTIONAL MATCH(p)-[i:HAS_INTEREST]->(it:Tag) WHERE it.name=$tag
WITH p,count(i) AS ic
WITH collect([p, ic]) AS rows
CALL {
  UNWIND $VBI8 AS row
  RETURN apoc.map.fromPairs(collect([toString(row[0]), row[1]])) AS counts
}
UNWIND rows AS x
WITH x[0] AS p, 100*x[1]+counts[toString(id(x[0]))] AS score
WHERE score>0
OPTIONAL MATCH(p)-[k:KNOWS]-(friend:Person)
WITH p.id AS pid,score,friend.id AS fid,count(k) AS multiplicity
OPTIONAL MATCH(friend:Person {id:fid})-[fi:HAS_INTEREST]->(ft:Tag) WHERE ft.name=$tag
WITH pid,score,fid,multiplicity,count(fi) AS fic
WITH collect([pid, score, fid, multiplicity, fic]) AS rows
CALL {
  UNWIND $VBI8 AS row
  RETURN apoc.map.fromPairs(collect([toString(row[0]), row[1]])) AS counts
}
UNWIND rows AS x
WITH counts, x[0] AS pid, x[1] AS score, x[2] AS fid, x[3] AS multiplicity, x[4] AS fic
OPTIONAL MATCH(friend:Person {id:fid})
WITH pid,score,multiplicity,fic,coalesce(counts[toString(id(friend))],0) AS fmc
RETURN pid AS personId,score,coalesce(sum(multiplicity*(100*fic+fmc)),0) AS friendsScore
ORDER BY score+friendsScore DESC,personId ASC LIMIT 100
