MATCH (person1:PERSON { id: {} })-[path : KNOWS* ALL SHORTEST 1..]-(person2:PERSON {id: {} })
WITH nodes(path) AS nodes_in_path,
     properties(rels(path), 'ic14_weight') AS edgeWeights
UNWIND edgeWeights AS edgeWeight
WITH nodes_in_path, SUM(edgeWeight) AS w
UNWIND nodes_in_path as node
WITH COLLECT(node.id) as personIdsInPath,w
RETURN personIdsInPath, w AS pathWeight
ORDER BY w DESC;
