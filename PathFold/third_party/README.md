# Third-party Libraries

NeuG relies on several third-party libraries to provide its functionality. In some cases, we apply patches to ensure compatibility and stability across different platforms.

The patches (`abseil-cpp.patch`, `brpc_cmake.patch`, `gflags.patch`, `leveldb.patch`, `protobuf.patch`) are already applied to the vendored sources. They are kept to document the changes; the build only checks that they are in place and does not modify the vendored files. `yaml-cpp/src/emitterutils.cpp` also includes `<cstdint>`, which newer GCC versions need.

### LevelDB

We use LevelDB version 1.23, with modifications to address compiler warnings related to variable usage.

### Protobuf

We use Protobuf version 3.21.9, including the changes from [this pull request](https://github.com/protocolbuffers/protobuf/pull/10188).