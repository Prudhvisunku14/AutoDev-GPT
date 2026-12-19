# devpilot/verify-cpp:1: C and C++ programs built with CMake. Built and self-tested by `devpilot setup --stack cpp-cmake`.
FROM debian:bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends g++ make cmake python3-minimal && rm -rf /var/lib/apt/lists/*
COPY common/ /opt/verify/
USER 65534:65534
WORKDIR /workspace
