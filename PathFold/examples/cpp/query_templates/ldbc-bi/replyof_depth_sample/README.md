# REPLYOF Depth Sample

This sample builds a tiny LDBC-like database with one `POST` root and a
`COMMENT -[:REPLYOF]-> COMMENT ... -> POST` chain whose deepest path is longer
than 30 hops.

Run:

```bash
python3 examples/cpp/query_templates/ldbc-bi/replyof_depth_sample/build_and_export.py
```

Defaults:

- database: `build/replyof-depth-sample-db`
- exported CSV: `build/replyof-message-depths.csv`
- deepest path length: `35`

The export query is:

```cypher
COPY (
  MATCH (post:Post)<-[e:REPLYOF*0..4294967295]-(message:COMMENT:POST)
  RETURN
    message.id AS messageId,
    post.id AS postId,
    length(e) AS replyOfLength
  ORDER BY
    replyOfLength ASC,
    messageId ASC,
    postId ASC
) TO '__OUTPUT_CSV__' (HEADER = true, DELIMITER = ',');
```

Expected CSV shape:

```text
messageId,postId,replyOfLength
0,0,0
1,0,1
...
35,0,35
```
