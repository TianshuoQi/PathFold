# Shared by the unit-test and examples build entry points.
if(TARGET inc_test_support)
  return()
endif()

set(INC_FRAMEWORK framework)
set(INC_WORKLOADS ${INC_FRAMEWORK}/workloads)
set(INC_INDEX_CATALOG_SOURCES
    ${INC_FRAMEWORK}/index_registry.cpp
    ${INC_WORKLOADS}/bi/index_specs.cpp
    ${INC_WORKLOADS}/ic/index_specs.cpp
    ${INC_WORKLOADS}/lsqb/index_specs.cpp
    ${INC_WORKLOADS}/finbench/index_specs.cpp
    ${INC_WORKLOADS}/hetionet/index_specs.cpp)

add_library(inc_index_catalog STATIC ${INC_INDEX_CATALOG_SOURCES})
target_include_directories(inc_index_catalog PUBLIC ${CMAKE_CURRENT_SOURCE_DIR})
set(INC_INDEX_DEFINITION_ROOT "${CMAKE_CURRENT_SOURCE_DIR}/index" CACHE PATH
    "Immutable index definitions used by maintenance tests")
target_compile_definitions(inc_index_catalog PRIVATE
  INC_INDEX_ROOT="${INC_INDEX_DEFINITION_ROOT}")

add_library(inc_test_support STATIC
  ${INC_FRAMEWORK}/test_common.cpp
  ${INC_FRAMEWORK}/test_driver.cpp
  ${INC_WORKLOADS}/bi/validation.cpp
  ${INC_WORKLOADS}/ic/validation.cpp
  ${INC_WORKLOADS}/finbench/validation.cpp
  ${INC_WORKLOADS}/finbench/validation_complex.cpp)
target_include_directories(
  inc_test_support PUBLIC ${CMAKE_CURRENT_SOURCE_DIR}
                   PRIVATE ../../include)
target_compile_definitions(
  inc_test_support
  PRIVATE INC_TEST_ROOT="${CMAKE_CURRENT_SOURCE_DIR}")
target_link_libraries(inc_test_support PUBLIC inc_index_catalog neug)
if(WITH_MIMALLOC)
  target_compile_definitions(inc_test_support PRIVATE NEUG_INC_WITH_MIMALLOC)
endif()
target_link_libraries(
  inc_test_support PRIVATE ${GLOG_LIBRARIES} ${YAML_CPP_LIBRARIES}
                          ${OPENSSL_LIBRARIES} ${CRYPTO_LIB})

# One query list drives the C++ catalog, Python selector and CMake targets.
set(INC_QUERY_MANIFEST "${CMAKE_CURRENT_SOURCE_DIR}/index/exp1_queries.def")
set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS "${INC_QUERY_MANIFEST}")
file(STRINGS "${INC_QUERY_MANIFEST}" INC_QUERY_ROWS)
set(INC_INDEX_TEST_TARGETS)
set(INC_QUERY_COUNT 0)
foreach(ROW IN LISTS INC_QUERY_ROWS)
  if(ROW MATCHES "^//" OR ROW STREQUAL "")
    continue()
  endif()
  string(REGEX MATCHALL "\"[^\"]+\"" FIELDS "${ROW}")
  list(LENGTH FIELDS FIELD_COUNT)
  if(NOT FIELD_COUNT EQUAL 4 OR NOT ROW MATCHES "^INC_QUERY\\(")
    message(FATAL_ERROR "Invalid Exp1 query row: ${ROW}")
  endif()
  list(GET FIELDS 0 WORKLOAD)
  list(GET FIELDS 2 INDEX_NAME)
  list(GET FIELDS 3 QUERY_DIRECTORY)
  foreach(FIELD WORKLOAD INDEX_NAME QUERY_DIRECTORY)
    string(REPLACE "\"" "" ${FIELD} "${${FIELD}}")
  endforeach()
  foreach(KIND bench verify)
    set(ENTRY "${INC_WORKLOADS}/${WORKLOAD}/${QUERY_DIRECTORY}/${KIND}.cpp")
    if(EXISTS "${CMAKE_CURRENT_SOURCE_DIR}/${ENTRY}")
      set(TEST_TARGET ${KIND}_${INDEX_NAME})
      add_executable(${TEST_TARGET} ${ENTRY})
      target_link_libraries(${TEST_TARGET} PRIVATE inc_test_support)
      if(WORKLOAD STREQUAL "bi")
        set(OUTPUT_QUERY ${INDEX_NAME})
      else()
        set(OUTPUT_QUERY ${QUERY_DIRECTORY})
      endif()
      set_target_properties(${TEST_TARGET} PROPERTIES RUNTIME_OUTPUT_DIRECTORY
        "${CMAKE_BINARY_DIR}/tests/inc/${WORKLOAD}/${OUTPUT_QUERY}")
      list(APPEND INC_INDEX_TEST_TARGETS ${TEST_TARGET})
    elseif(KIND STREQUAL "bench")
      message(FATAL_ERROR "Missing Exp1 benchmark entry: ${ENTRY}")
    endif()
  endforeach()
  math(EXPR INC_QUERY_COUNT "${INC_QUERY_COUNT}+1")
endforeach()
if(NOT INC_QUERY_COUNT EQUAL 47)
  message(FATAL_ERROR "Exp1 requires 47 queries; found ${INC_QUERY_COUNT}")
endif()

add_executable(verify_bi5_where ${INC_WORKLOADS}/bi/bi5/verify_where.cpp)
target_link_libraries(verify_bi5_where PRIVATE inc_test_support)
set_target_properties(verify_bi5_where PROPERTIES RUNTIME_OUTPUT_DIRECTORY
  "${CMAKE_BINARY_DIR}/tests/inc/bi/bi5")
list(APPEND INC_INDEX_TEST_TARGETS verify_bi5_where)
add_custom_target(inc_index_tests DEPENDS ${INC_INDEX_TEST_TARGETS})

add_executable(bench_bi_all ${INC_WORKLOADS}/bi/bench_all.cpp)
target_link_libraries(bench_bi_all PRIVATE inc_test_support)
add_executable(verify_bi_all ${INC_WORKLOADS}/bi/verify_all.cpp)
target_link_libraries(verify_bi_all PRIVATE inc_test_support)
set_target_properties(bench_bi_all verify_bi_all PROPERTIES
  RUNTIME_OUTPUT_DIRECTORY "${CMAKE_BINARY_DIR}/tests/inc/bi")
add_dependencies(inc_index_tests bench_bi_all verify_bi_all)

add_executable(verify_bi_count_batches ${INC_WORKLOADS}/bi/verify_count_batches.cpp)
target_link_libraries(verify_bi_count_batches PRIVATE inc_test_support)
set_target_properties(verify_bi_count_batches PROPERTIES RUNTIME_OUTPUT_DIRECTORY
  "${CMAKE_BINARY_DIR}/tests/inc/bi")
add_dependencies(inc_index_tests verify_bi_count_batches)

add_executable(verify_bi_mirror_batches ${INC_WORKLOADS}/bi/verify_mirror_batches.cpp)
target_link_libraries(verify_bi_mirror_batches PRIVATE inc_test_support)
set_target_properties(verify_bi_mirror_batches PROPERTIES RUNTIME_OUTPUT_DIRECTORY
  "${CMAKE_BINARY_DIR}/tests/inc/bi")
add_dependencies(inc_index_tests verify_bi_mirror_batches)

add_executable(verify_bi11_parallel ${INC_WORKLOADS}/bi/verify_bi11_parallel.cpp)
target_link_libraries(verify_bi11_parallel PRIVATE inc_test_support)
set_target_properties(verify_bi11_parallel PROPERTIES RUNTIME_OUTPUT_DIRECTORY
  "${CMAKE_BINARY_DIR}/tests/inc/bi")
add_dependencies(inc_index_tests verify_bi11_parallel)

add_executable(verify_bi13_boundaries ${INC_WORKLOADS}/bi/bi13/verify_boundaries.cpp)
target_link_libraries(verify_bi13_boundaries PRIVATE inc_test_support)
set_target_properties(verify_bi13_boundaries PROPERTIES RUNTIME_OUTPUT_DIRECTORY
  "${CMAKE_BINARY_DIR}/tests/inc/bi")
add_dependencies(inc_index_tests verify_bi13_boundaries)

add_executable(verify_bi_carrier_counts ${INC_WORKLOADS}/bi/verify_carrier_counts.cpp)
target_link_libraries(verify_bi_carrier_counts PRIVATE inc_test_support)
set_target_properties(verify_bi_carrier_counts PROPERTIES RUNTIME_OUTPUT_DIRECTORY
  "${CMAKE_BINARY_DIR}/tests/inc/bi")
add_dependencies(inc_index_tests verify_bi_carrier_counts)

add_executable(verify_bi_recursive_counts ${INC_WORKLOADS}/bi/verify_recursive_counts.cpp)
target_link_libraries(verify_bi_recursive_counts PRIVATE inc_test_support)
set_target_properties(verify_bi_recursive_counts PROPERTIES RUNTIME_OUTPUT_DIRECTORY
  "${CMAKE_BINARY_DIR}/tests/inc/bi")
add_dependencies(inc_index_tests verify_bi_recursive_counts)

add_executable(verify_benchmark_session ${INC_WORKLOADS}/bi/verify_benchmark_session.cpp)
target_link_libraries(verify_benchmark_session PRIVATE inc_test_support)
set_target_properties(verify_benchmark_session PROPERTIES RUNTIME_OUTPUT_DIRECTORY
  "${CMAKE_BINARY_DIR}/tests/inc/bi")
add_dependencies(inc_index_tests verify_benchmark_session)

add_executable(verify_ic_paths ${INC_WORKLOADS}/ic/verify_paths.cpp)
target_link_libraries(verify_ic_paths PRIVATE inc_test_support)
set_target_properties(verify_ic_paths PROPERTIES RUNTIME_OUTPUT_DIRECTORY
  "${CMAKE_BINARY_DIR}/tests/inc/ic")
add_dependencies(inc_index_tests verify_ic_paths)

add_executable(verify_finbench_aggregates ${INC_WORKLOADS}/finbench/verify_aggregates.cpp)
target_link_libraries(verify_finbench_aggregates PRIVATE inc_test_support)
set_target_properties(verify_finbench_aggregates PROPERTIES RUNTIME_OUTPUT_DIRECTORY
  "${CMAKE_BINARY_DIR}/tests/inc/finbench")
add_dependencies(inc_index_tests verify_finbench_aggregates)

add_executable(verify_hetionet_counts ${INC_WORKLOADS}/hetionet/verify_counts.cpp)
target_link_libraries(verify_hetionet_counts PRIVATE inc_test_support)
set_target_properties(verify_hetionet_counts PROPERTIES RUNTIME_OUTPUT_DIRECTORY
  "${CMAKE_BINARY_DIR}/tests/inc/hetionet")
add_dependencies(inc_index_tests verify_hetionet_counts)

add_executable(verify_hetionet ${INC_WORKLOADS}/hetionet/verify.cpp)
target_link_libraries(verify_hetionet PRIVATE inc_test_support)
set_target_properties(verify_hetionet PROPERTIES RUNTIME_OUTPUT_DIRECTORY
  "${CMAKE_BINARY_DIR}/tests/inc/hetionet")
add_dependencies(inc_index_tests verify_hetionet)

add_executable(verify_finbench_complex ${INC_WORKLOADS}/finbench/verify_complex.cpp)
target_link_libraries(verify_finbench_complex PRIVATE inc_test_support)
set_target_properties(verify_finbench_complex PROPERTIES RUNTIME_OUTPUT_DIRECTORY
  "${CMAKE_BINARY_DIR}/tests/inc/finbench")
add_dependencies(inc_index_tests verify_finbench_complex)

add_executable(verify_key_membership ${INC_WORKLOADS}/finbench/verify_key_membership.cpp)
target_link_libraries(verify_key_membership PRIVATE inc_test_support)
set_target_properties(verify_key_membership PROPERTIES RUNTIME_OUTPUT_DIRECTORY
  "${CMAKE_BINARY_DIR}/tests/inc/finbench")
add_dependencies(inc_index_tests verify_key_membership)

# Tiny-graph maintenance/recovery audit and Exp1 catalog consistency gates.
# Restored from e6a58b16 (dropped in a0db660b).
add_executable(verify_incremental_audit ${INC_FRAMEWORK}/regression/verify_incremental_audit.cpp)
target_link_libraries(verify_incremental_audit PRIVATE inc_test_support)
set_target_properties(verify_incremental_audit PROPERTIES RUNTIME_OUTPUT_DIRECTORY
  "${CMAKE_BINARY_DIR}/tests/inc")
add_executable(verify_fill_session ${INC_FRAMEWORK}/regression/verify_fill_session.cpp)
if(NOT BUILD_HTTP_SERVER)
  target_sources(verify_fill_session PRIVATE ${CMAKE_SOURCE_DIR}/src/server/neug_db_session.cc)
endif()
target_link_libraries(verify_fill_session PRIVATE inc_test_support)
set_target_properties(verify_fill_session PROPERTIES RUNTIME_OUTPUT_DIRECTORY
  "${CMAKE_BINARY_DIR}/tests/inc")
add_executable(incremental_audit_query_runner ${INC_FRAMEWORK}/regression/incremental_audit_query_runner.cpp)
target_link_libraries(incremental_audit_query_runner PRIVATE inc_test_support)
set_target_properties(incremental_audit_query_runner PROPERTIES RUNTIME_OUTPUT_DIRECTORY
  "${CMAKE_BINARY_DIR}/tests/inc")
add_custom_target(check_incremental_audit
  COMMAND $<TARGET_FILE:verify_incremental_audit>
  COMMAND $<TARGET_FILE:verify_fill_session>
  COMMAND python3 ${CMAKE_CURRENT_SOURCE_DIR}/${INC_FRAMEWORK}/regression/replay_incremental_audit.py
    --runner $<TARGET_FILE:incremental_audit_query_runner>
  DEPENDS verify_incremental_audit verify_fill_session incremental_audit_query_runner
  USES_TERMINAL)

add_executable(verify_exp1_catalog ${INC_FRAMEWORK}/regression/verify_exp1_catalog.cpp)
target_link_libraries(verify_exp1_catalog PRIVATE inc_index_catalog)
target_compile_definitions(verify_exp1_catalog PRIVATE
  INC_WORKLOAD_ROOT="${CMAKE_CURRENT_SOURCE_DIR}/${INC_WORKLOADS}")
set_target_properties(verify_exp1_catalog PROPERTIES RUNTIME_OUTPUT_DIRECTORY
  "${CMAKE_BINARY_DIR}/tests/inc")
add_custom_target(check_exp1_catalog
  COMMAND $<TARGET_FILE:verify_exp1_catalog>
  DEPENDS verify_exp1_catalog
  USES_TERMINAL)
# Build reference-script runners alongside the Exp1 framework.
add_library(bi_test_support STATIC bi_test_common.cpp bi_test_driver.cpp)
target_include_directories(bi_test_support PUBLIC ${CMAKE_CURRENT_SOURCE_DIR}
  PRIVATE ../../include)
target_compile_definitions(bi_test_support PRIVATE
  INC_TEST_ROOT="${CMAKE_CURRENT_SOURCE_DIR}")
target_link_libraries(bi_test_support PUBLIC neug PRIVATE
  ${GLOG_LIBRARIES} ${YAML_CPP_LIBRARIES} ${OPENSSL_LIBRARIES} ${CRYPTO_LIB})
add_executable(verify_bi_reference_scripts verify_reference_scripts.cpp)
target_link_libraries(verify_bi_reference_scripts PRIVATE bi_test_support)
set_target_properties(verify_bi_reference_scripts PROPERTIES
  RUNTIME_OUTPUT_DIRECTORY "${CMAKE_BINARY_DIR}/tests/inc")
foreach(KIND bench verify)
  add_executable(${KIND}_bi14 bi/bi14/${KIND}.cpp)
  target_link_libraries(${KIND}_bi14 PRIVATE bi_test_support)
  set_target_properties(${KIND}_bi14 PROPERTIES
    RUNTIME_OUTPUT_DIRECTORY "${CMAKE_BINARY_DIR}/tests/inc/bi/bi14")
endforeach()
add_custom_target(bi_index_tests DEPENDS inc_index_tests
  verify_bi_reference_scripts bench_bi14 verify_bi14)
add_custom_target(inc_tests DEPENDS bi_index_tests)
