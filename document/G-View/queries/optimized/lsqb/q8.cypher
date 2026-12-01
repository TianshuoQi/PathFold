UNWIND $VQ8 AS row
RETURN coalesce(sum(row[2]), 0) AS count
