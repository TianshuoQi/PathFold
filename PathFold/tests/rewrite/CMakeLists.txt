# Explicit heavyweight targets: ordinary unit-test discovery never opens SF1 DBs.
find_package(Python3 COMPONENTS Interpreter REQUIRED)
foreach(mode IN ITEMS correctness performance)
  set(extra_args)
  if(mode STREQUAL "correctness")
    list(APPEND extra_args --correctness-only)
  endif()
  add_custom_target(check_rewrite_${mode}
    COMMAND ${Python3_EXECUTABLE} -B ${CMAKE_CURRENT_SOURCE_DIR}/run.py
            --build-dir ${CMAKE_BINARY_DIR} ${extra_args}
    WORKING_DIRECTORY ${CMAKE_SOURCE_DIR}
    USES_TERMINAL
    COMMENT "Current-checkout rewrite ${mode} regression (requires local graph fixtures)")
endforeach()
