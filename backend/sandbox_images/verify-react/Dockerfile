# devpilot/verify-react:1: the runtime of the react-vitest recipe (app/verification/recipes.py), for a React component of a
# multi-stack project. Built and self-tested by `devpilot setup --stack react-vite`. Build context: this folder.
FROM node:24-bookworm-slim

WORKDIR /opt/verify
COPY package.json package-lock.json ./
# Lifecycle scripts are never run, and only the locked versions are installed.
RUN npm ci --ignore-scripts --no-audit --no-fund && npm cache clean --force

# The fixed entry the recipe calls: it copies the component's approved files from /workspace/<component> into /tmp/app (the
# workspace is read-only and holds no node_modules), links /opt/verify/node_modules beside them, and runs Vitest with
# DevPilot's own config, its cache in /tmp. Native binaries stay under /opt/verify, because /tmp is noexec.
COPY run-vitest.mjs vitest.config.mjs /opt/verify/

USER 65534:65534
WORKDIR /workspace
