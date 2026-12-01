
file(GLOB GS_TEST_FILES RELATIVE "${CMAKE_CURRENT_SOURCE_DIR}" "${CMAKE_CURRENT_SOURCE_DIR}/*.cc")

include_directories(${CMAKE_CURRENT_BINARY_DIR}/../../src/compiler)

set(NEUG_LIBRARIES neug)
find_package(OpenSSL REQUIRED)

set(BRPC_WITH_GLOG 1)

# LOAD json needs the json extension (-DBUILD_EXTENSIONS=json).
if (BUILD_EXTENSIONS AND "json" IN_LIST BUILD_EXTENSIONS)
    add_neug_test(test_extension test_extension.cc
        ENVIRONMENT "FLEX_DATA_DIR=${PROJECT_SOURCE_DIR}/example_dataset/tinysnb")
endif()

# Schema tests
add_neug_test(schema_test schema_test.cc)

# Logical delete tests
add_neug_test(logical_delete_test logical_delete_test.cc)
add_neug_test(relationship_immutable_identity_test relationship_immutable_identity_test.cc)
add_neug_test(intersect_edge_bindings_test intersect_edge_bindings_test.cc)

add_neug_test(test_indexer test_indexer.cc)

add_neug_test(test_connection test_connection.cc)
add_neug_test(statistics_collection_config_test statistics_collection_config_test.cc
    # Degree, pair and property statistics are collected only for the selection
    # estimator or the rewrite search (degree_statistics_limits.h).
    ENVIRONMENT NEUG_CARDINALITY_ESTIMATOR=selection NEUG_INDEX_REWRITE_SEARCH_MODE=search)

add_neug_test(pattern_ir_test pattern_ir_test.cc)
add_neug_test(index_candidate_enumerator_test index_candidate_enumerator_test.cc)
add_neug_test(index_candidate_binding_test index_candidate_binding_test.cc)
add_neug_test(index_rewrite_metadata_test index_rewrite_metadata_test.cc
    # Degree, pair and property statistics are collected only for the selection
    # estimator or the rewrite search (degree_statistics_limits.h).
    ENVIRONMENT NEUG_CARDINALITY_ESTIMATOR=selection NEUG_INDEX_REWRITE_SEARCH_MODE=search)
add_neug_test(execution_cost_physical_columns_test execution_cost_physical_columns_test.cc
    # Degree, pair and property statistics are collected only for the selection
    # estimator or the rewrite search (degree_statistics_limits.h).
    ENVIRONMENT NEUG_CARDINALITY_ESTIMATOR=selection NEUG_INDEX_REWRITE_SEARCH_MODE=search)
add_neug_test(correlated_match_planning_test correlated_match_planning_test.cc)
add_neug_test(partial_count_candidate_test partial_count_candidate_test.cc)
add_neug_test(edge_expand_get_v_fusion_test edge_expand_get_v_fusion_test.cc)
add_neug_test(complete_aggregate_metadata_test complete_aggregate_metadata_test.cc)
add_neug_test(fill_projection_metadata_test fill_projection_metadata_test.cc)
add_neug_test(index_candidate_optional_execution_test index_candidate_optional_execution_test.cc)
add_neug_test(index_candidate_extended_execution_test index_candidate_extended_execution_test.cc)
add_neug_test(computation_prefix_binding_test computation_prefix_binding_test.cc)
add_neug_test(computation_prefix_rewrite_metadata_test computation_prefix_rewrite_metadata_test.cc
    # Degree, pair and property statistics are collected only for the selection
    # estimator or the rewrite search (degree_statistics_limits.h).
    ENVIRONMENT NEUG_CARDINALITY_ESTIMATOR=selection NEUG_INDEX_REWRITE_SEARCH_MODE=search)
add_neug_test(terminal_set_prefix_test terminal_set_prefix_test.cc
    # Degree, pair and property statistics are collected only for the selection
    # estimator or the rewrite search (degree_statistics_limits.h).
    ENVIRONMENT NEUG_CARDINALITY_ESTIMATOR=selection NEUG_INDEX_REWRITE_SEARCH_MODE=search)
add_neug_test(variadic_rel_build_metadata_test variadic_rel_build_metadata_test.cc)
add_neug_test(schema_facts_test schema_facts_test.cc)

# Invoked by Python rewrite differential tests with a JSON fixture, not CTest
# without arguments. It always creates and removes its own temporary database.
if(EXISTS "${CMAKE_CURRENT_SOURCE_DIR}/index_rewrite_fixture_runner.cc")
    add_executable(index_rewrite_fixture_runner index_rewrite_fixture_runner.cc)
    target_include_directories(index_rewrite_fixture_runner PRIVATE ../../include)
    target_link_libraries(index_rewrite_fixture_runner PRIVATE neug)
endif()

if (BUILD_HTTP_SERVER)
    add_neug_test(test_http_server test_http_server.cc)
    # These exercise the MVCC server path through NeugDBService, whose sources
    # (src/server) and brpc/bthread headers exist only with BUILD_HTTP_SERVER.
    add_neug_test(staged_count_sum_transactions_test staged_count_sum_transactions_test.cc)
    add_neug_test(generated_weight_transactions_test generated_weight_transactions_test.cc)
    add_neug_test(recursive_fill_transactions_test recursive_fill_transactions_test.cc)
    add_neug_test(vertex_pushdown_transactions_test vertex_pushdown_transactions_test.cc)
    add_neug_test(temporal_predicate_transactions_test temporal_predicate_transactions_test.cc)
    add_neug_test(source_default_transactions_test source_default_transactions_test.cc)
    add_neug_test(source_initialization_reuse_test source_initialization_reuse_test.cc)
    add_neug_test(clean_refresh_transactions_test clean_refresh_transactions_test.cc)
    add_neug_test(relationship_presence_transactions_test relationship_presence_transactions_test.cc)
    add_neug_test(relationship_boolean_transactions_test relationship_boolean_transactions_test.cc)
    add_neug_test(grouped_count_max_transactions_test grouped_count_max_transactions_test.cc)
endif()
