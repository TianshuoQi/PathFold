add_library(neug_fill
        OBJECT
        definition/fill_index_definition.cpp
        definition/schema_facts.cpp
        definition/fill_index_aux_info.cpp
        definition/workload_fill_index_aux_info.cpp
        definition/fill_index_expr_converter.cpp
        definition/fill_functional_assumption.cpp
        build/bind_fill.cpp)

add_dependencies(neug_fill neug_plan_proto)

# Query rewriting with FILL indexes: RewriterV4 drives the embedding, rules,
# apply and pass sources below.
add_library(neug_fill_rewrite
        OBJECT
        rewrite/rewriter_v4.cpp
        rewrite/rewriter_v4_helpers.cpp
        rewrite/rewrite_order.cpp
        rewrite/bound_rewrite_trace.cpp
        rewrite/endpoint_projection_contract.cpp
        rewrite/embedding/rewriter_v4_embedding.cpp
        rewrite/embedding/fill_predicate_implication.cpp
        rewrite/rules/rewriter_v4_aggregate_rules.cpp
        rewrite/apply/rewriter_v4_apply.cpp
        rewrite/passes/aggregate_endpoint_set_rewriter.cpp
        rewrite/passes/computation_prefix_rewriter.cpp
        rewrite/passes/distinct_count_partition_normalizer.cpp
        rewrite/passes/complete_key_group_rewriter.cpp
        rewrite/passes/filtered_count_normalizer.cpp
        rewrite/passes/partial_count_rewriter.cpp
        rewrite/passes/same_attribute_edge_rewriter.cpp
        rewrite/passes/weighted_pattern_index_rewriter.cpp
        rewrite/passes/windowed_pattern_index_rewriter.cpp
        rewrite/passes/whole_query/rewriter_v4_whole_query.cpp)

add_dependencies(neug_fill_rewrite neug_plan_proto)

set(ALL_OBJECT_FILES
        ${ALL_OBJECT_FILES} $<TARGET_OBJECTS:neug_fill> $<TARGET_OBJECTS:neug_fill_rewrite>
        PARENT_SCOPE)
