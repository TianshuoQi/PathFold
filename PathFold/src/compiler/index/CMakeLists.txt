add_library(neug_index_candidates OBJECT
    index_candidate_enumerator.cpp
    computation_prefix_enumerator.cpp
    bound_index_candidate_adapter.cpp)
add_dependencies(neug_index_candidates neug_plan_proto)
set(ALL_OBJECT_FILES
    ${ALL_OBJECT_FILES} $<TARGET_OBJECTS:neug_index_candidates>
    PARENT_SCOPE)
