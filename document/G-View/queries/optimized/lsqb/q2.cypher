UNWIND $VQ2F + $VQ2R AS row
MATCH (:Person)-[knows:KNOWS]->(:Person) WHERE id(knows) = row[0]
RETURN coalesce(sum(row[1]), 0) AS count
