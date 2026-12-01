// First build: execute this file, then parameter.cypher with literal parameters.
// Parameter rebuild: use render_bi_node_indexes.apply_setup to unregister old FILL definitions.
ALTER TABLE TAG ADD IF NOT EXISTS bi2Window1MessageCount INT64 DEFAULT 0;
ALTER TABLE TAG ADD IF NOT EXISTS bi2Window2MessageCount INT64 DEFAULT 0;
