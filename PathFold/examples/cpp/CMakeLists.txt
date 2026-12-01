find_package(OpenSSL REQUIRED)

add_executable(query_runner query_runner.cc)
target_include_directories(query_runner PRIVATE ../../include)
target_link_libraries(query_runner PUBLIC neug)
target_link_libraries(query_runner PRIVATE ${GLOG_LIBRARIES} ${YAML_CPP_LIBRARIES} ${OPENSSL_LIBRARIES} ${CRYPTO_LIB})

add_executable(enumerate_bi_history enumerate_bi_history.cc)
target_include_directories(enumerate_bi_history PRIVATE ../../include)
target_link_libraries(enumerate_bi_history PRIVATE neug)


# Incremental index runners and their fixtures live together under tests/inc.
# They do not require BUILD_TEST (and therefore gtest).
if(NOT TARGET inc_test_support)
  add_subdirectory(${CMAKE_SOURCE_DIR}/tests/inc ${CMAKE_CURRENT_BINARY_DIR}/inc_tests)
endif()
add_subdirectory(${CMAKE_SOURCE_DIR}/tests/verify ${CMAKE_CURRENT_BINARY_DIR}/verify_tests)

add_executable(estimate_index_queries estimate_index_queries.cc)
target_include_directories(estimate_index_queries PRIVATE ../../include)
target_link_libraries(estimate_index_queries PRIVATE neug protobuf::libprotobuf)

# Metadata-only production discovery checks; never opens or executes a graph.
add_executable(check_index_rewrites check_index_rewrites.cc)
target_include_directories(check_index_rewrites PRIVATE ../../include)
target_link_libraries(check_index_rewrites PRIVATE neug)

add_executable(benchmark_index_queries benchmark_index_queries.cc)
target_include_directories(benchmark_index_queries PRIVATE ../../include)
target_link_libraries(benchmark_index_queries PRIVATE neug ${OPENSSL_LIBRARIES} ${CRYPTO_LIB})

# Social transaction replay does not require the HTTP service or gtest.
if(NOT TARGET replay_social_transactions)
  add_subdirectory(${CMAKE_SOURCE_DIR}/tests/transaction ${CMAKE_CURRENT_BINARY_DIR}/transaction_tests)
endif()
