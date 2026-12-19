# devpilot/verify-ml:1: data science and classical machine learning, scripts and notebooks.
# Built and self-tested by `devpilot setup --stack python-ml`. Build context: backend/sandbox_images.
FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_NO_CACHE_DIR=1
# OpenMP, which LightGBM and XGBoost load at run time.
RUN apt-get update && apt-get install -y --no-install-recommends libgomp1 && rm -rf /var/lib/apt/lists/*
COPY verify-ml/requirements.txt /opt/verify/requirements.txt
# Wheels only, and only the pinned set: no package's setup code runs.
RUN python -m pip install --no-deps --only-binary=:all: -r /opt/verify/requirements.txt && python -m pip check
COPY common/ /opt/verify/
USER 65534:65534
WORKDIR /workspace
