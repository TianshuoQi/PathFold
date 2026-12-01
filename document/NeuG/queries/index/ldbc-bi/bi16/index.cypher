// First build: execute this file, then parameter.cypher with literal parameters.
// Parameter rebuild: use render_bi_node_indexes.apply_setup to unregister old FILL definitions.
ALTER TABLE PERSON ADD IF NOT EXISTS bi16MessageCountA INT64 DEFAULT 0;
ALTER TABLE PERSON ADD IF NOT EXISTS bi16MessageCountB INT64 DEFAULT 0;
