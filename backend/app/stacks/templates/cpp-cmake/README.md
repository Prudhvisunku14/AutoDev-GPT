# {{name}}

Needs CMake 3.25 or later and a C++20 compiler.

```
cmake -S . -B build
cmake --build build --config Release
ctest --test-dir build -C Release --output-on-failure
```
