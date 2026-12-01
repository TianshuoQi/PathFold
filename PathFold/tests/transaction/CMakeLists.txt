if (BUILD_TEST AND BUILD_HTTP_SERVER AND NOT TARGET transaction_test)
	add_neug_test(
		transaction_test
		test_insert_transaction.cc
		test_update_transaction.cc
		test_acid.cc)
endif()

if(NOT TARGET verify_bi_social_transactions)
  add_executable(verify_bi_social_transactions verify_bi_social_transactions.cpp)
  target_link_libraries(verify_bi_social_transactions PRIVATE neug ${GLOG_LIBRARIES}
                        ${YAML_CPP_LIBRARIES} ${OPENSSL_LIBRARIES} ${CRYPTO_LIB})
  set_target_properties(verify_bi_social_transactions PROPERTIES
    RUNTIME_OUTPUT_DIRECTORY "${CMAKE_BINARY_DIR}/tests/transaction")
endif()

if(NOT TARGET verify_bi_transaction_recovery)
  add_executable(verify_bi_transaction_recovery verify_bi_transaction_recovery.cpp)
  target_link_libraries(verify_bi_transaction_recovery PRIVATE neug ${GLOG_LIBRARIES}
                        ${YAML_CPP_LIBRARIES} ${OPENSSL_LIBRARIES} ${CRYPTO_LIB})
  set_target_properties(verify_bi_transaction_recovery PROPERTIES
    RUNTIME_OUTPUT_DIRECTORY "${CMAKE_BINARY_DIR}/tests/transaction")
endif()

if(NOT TARGET benchmark_bi_transactions)
  add_executable(benchmark_bi_transactions benchmark_bi_transactions.cpp)
  target_link_libraries(benchmark_bi_transactions PRIVATE neug ${GLOG_LIBRARIES}
                        ${YAML_CPP_LIBRARIES} ${OPENSSL_LIBRARIES} ${CRYPTO_LIB})
  set_target_properties(benchmark_bi_transactions PROPERTIES
    RUNTIME_OUTPUT_DIRECTORY "${CMAKE_BINARY_DIR}/tests/transaction")
endif()

# Also included from examples/cpp, so real TP transaction replay can be built
# with the core library without brpc or the googletest suite.
if(NOT TARGET replay_social_transactions)
  add_executable(replay_social_transactions replay_social_transactions.cpp)
  target_link_libraries(replay_social_transactions PRIVATE neug ${GLOG_LIBRARIES}
                        ${YAML_CPP_LIBRARIES} ${OPENSSL_LIBRARIES} ${CRYPTO_LIB})
  set_target_properties(replay_social_transactions PROPERTIES
    RUNTIME_OUTPUT_DIRECTORY "${CMAKE_BINARY_DIR}/tests/transaction")
endif()

foreach(TP_REGRESSION tp_edge_atomicity_regression tp_wal_occurrence_regression tp_edge_batch_occurrence_regression
                      tp_carrier_delete_wal_regression fill_maintenance_profiler_test)
  if(NOT TARGET ${TP_REGRESSION})
    add_executable(${TP_REGRESSION} ${TP_REGRESSION}.cpp)
    target_link_libraries(${TP_REGRESSION} PRIVATE neug ${GLOG_LIBRARIES}
                          ${YAML_CPP_LIBRARIES} ${OPENSSL_LIBRARIES} ${CRYPTO_LIB})
    set_target_properties(${TP_REGRESSION} PROPERTIES
      RUNTIME_OUTPUT_DIRECTORY "${CMAKE_BINARY_DIR}/tests/transaction")
    if(BUILD_TEST)
      add_test(NAME ${TP_REGRESSION} COMMAND ${TP_REGRESSION})
      set_tests_properties(${TP_REGRESSION} PROPERTIES ENVIRONMENT "${NEUG_TEST_ENVIRONMENT}")
    endif()
  endif()
endforeach()
