# Apply a third_party/*.patch to its vendored source directory.
#
# The directory may be a git submodule (its own repository), a plain copy
# inside another repository (a vendored snapshot such as PathFold/), or a
# tree outside any repository. `git apply` resolves patch paths against the
# repository it discovers, so in a plain copy inside an outer repository it
# used to skip every hunk silently and still exit 0. GIT_CEILING_DIRECTORIES
# stops discovery at the directory itself: a submodule still finds its own
# .git, and a plain copy is patched in git's non-repository mode, relative to
# the directory.
#
# Idempotent: a patch whose reverse applies is already in place (a second
# configure, or a tree vendored after patching). A patch that neither applies
# nor is already applied stops the configure.
function(neug_apply_third_party_patch patch_file source_dir)
  get_filename_component(_name "${patch_file}" NAME)
  if(NOT EXISTS "${patch_file}")
    message(FATAL_ERROR "${_name} not found")
  endif()
  if(NOT IS_DIRECTORY "${source_dir}")
    message(FATAL_ERROR "${_name}: source directory ${source_dir} does not exist")
  endif()
  get_filename_component(_source "${source_dir}" ABSOLUTE)
  get_filename_component(_parent "${_source}" DIRECTORY)
  set(_git_apply ${CMAKE_COMMAND} -E env "GIT_CEILING_DIRECTORIES=${_parent}" git apply)
  execute_process(COMMAND ${_git_apply} --reverse --check "${patch_file}"
                  WORKING_DIRECTORY "${_source}"
                  RESULT_VARIABLE _reverse OUTPUT_QUIET ERROR_QUIET)
  if(_reverse EQUAL 0)
    message(STATUS "${_name}: already applied in ${_source}")
    return()
  endif()
  execute_process(COMMAND ${_git_apply} --check "${patch_file}"
                  WORKING_DIRECTORY "${_source}"
                  RESULT_VARIABLE _check ERROR_VARIABLE _check_error)
  if(NOT _check EQUAL 0)
    message(FATAL_ERROR "${_name} neither applies to nor is already applied in ${_source}:\n${_check_error}")
  endif()
  execute_process(COMMAND ${_git_apply} "${patch_file}"
                  WORKING_DIRECTORY "${_source}"
                  RESULT_VARIABLE _apply ERROR_VARIABLE _apply_error)
  if(NOT _apply EQUAL 0)
    message(FATAL_ERROR "Failed to apply ${_name} in ${_source}:\n${_apply_error}")
  endif()
  message(STATUS "${_name}: applied in ${_source}")
endfunction()
