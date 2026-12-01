# Install Neo4j GDS

The paper runtime uses Neo4j Community 5.26.28 with GDS 2.13.2. Install the plugin while Neo4j is stopped. Set `NEO4J_HOME` to the local distribution.

```bash
export NEO4J_HOME=/path/to/neo4j
curl -fL https://github.com/neo4j/graph-data-science/releases/download/2.13.2/neo4j-graph-data-science-2.13.2.jar \
  -o "$NEO4J_HOME/plugins/neo4j-graph-data-science-2.13.2.jar"
```

Configure the permissions required by GDS in `neo4j.conf`. After starting Neo4j, check the version with `RETURN gds.version()`. Use the APOC plugin shipped with that Neo4j distribution. Pass additional plugin, Neo4j, and Java locations through `--plugin-dir`, `--neo4j-home`, and `--java-home`. Experiment guides define timing for graph projection, weight construction, and shortest paths.
