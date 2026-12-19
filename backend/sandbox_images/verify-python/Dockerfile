# devpilot/verify-python:1: Python programs and services with third-party packages.
# Built and self-tested by `devpilot setup --stack python-app`. Build context: backend/sandbox_images.
FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_NO_CACHE_DIR=1
COPY verify-python/requirements.txt /opt/verify/requirements.txt
# Wheels only, and only the pinned set: no package's setup code runs.
RUN python -m pip install --no-deps --only-binary=:all: -r /opt/verify/requirements.txt && python -m pip check
COPY common/ /opt/verify/
USER 65534:65534
WORKDIR /workspace
