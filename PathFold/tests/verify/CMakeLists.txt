# Reuse the incremental suite's mutation helpers after the tests/bi migration.
if(NOT TARGET inc_test_support)
  add_subdirectory(${CMAKE_SOURCE_DIR}/tests/inc ${CMAKE_BINARY_DIR}/tests/inc)
endif()

if(NOT TARGET verify_bi_correctness)
  add_executable(verify_bi_correctness
    verify_bi_correctness.cpp bi_cases.cpp)
  target_link_libraries(verify_bi_correctness PRIVATE inc_test_support)
  set_target_properties(verify_bi_correctness PROPERTIES
    RUNTIME_OUTPUT_DIRECTORY "${CMAKE_BINARY_DIR}/tests/verify")
endif()

if(BUILD_HTTP_SERVER AND NOT TARGET verify_fill_exists_transactions)
  add_executable(verify_fill_exists_transactions ../update/test_fill_exists_transactions.cc)
  target_link_libraries(verify_fill_exists_transactions PRIVATE neug)
  set_target_properties(verify_fill_exists_transactions PROPERTIES
    RUNTIME_OUTPUT_DIRECTORY "${CMAKE_BINARY_DIR}/tests/update")
endif()
