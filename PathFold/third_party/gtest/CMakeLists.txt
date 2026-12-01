include(FetchContent)

# Disable WERROR for gtest.
set(CMAKE_COMPILE_WARNING_AS_ERROR FALSE)
# Disable LTO for gtest, since it uses an older version of CMake.
set(CMAKE_INTERPROCEDURAL_OPTIMIZATION FALSE)

# googletest 1.13.0, pinned by SHA-256. For an offline build pass
# -DFETCHCONTENT_SOURCE_DIR_GOOGLETEST=<extracted googletest-1.13.0>.
FetchContent_Declare(
        googletest
        URL https://github.com/google/googletest/archive/refs/tags/v1.13.0.tar.gz
        URL_HASH SHA256=ad7fdba11ea011c1d925b3289cf4af2c66a352e18d4c7264392fead75e919363
)
set(gtest_force_shared_crt ON CACHE BOOL "" FORCE)
FetchContent_MakeAvailable(googletest)
