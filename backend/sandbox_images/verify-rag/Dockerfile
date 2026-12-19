# devpilot/verify-rag:1: retrieval-augmented generation and other LLM applications.
# Built and self-tested by `devpilot setup --stack python-rag`. Build context: backend/sandbox_images.
FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_NO_CACHE_DIR=1
# OpenMP, which LightGBM and XGBoost load at run time.
RUN apt-get update && apt-get install -y --no-install-recommends libgomp1 && rm -rf /var/lib/apt/lists/*
COPY verify-rag/requirements.txt /opt/verify/requirements.txt
# Wheels only, and only the pinned set: no package's setup code runs.
RUN python -m pip install --no-deps --only-binary=:all: -r /opt/verify/requirements.txt && python -m pip check
COPY common/ /opt/verify/
USER 65534:65534
WORKDIR /workspace
