# devpilot/verify-node:1: Node.js services, APIs and command-line tools, in JavaScript or TypeScript.
# Built and self-tested by `devpilot setup --stack node-app`. Build context: backend/sandbox_images.
FROM node:24-bookworm-slim
# Python runs DevPilot's own stage runner; the project never uses it.
RUN apt-get update && apt-get install -y --no-install-recommends python3-minimal && rm -rf /var/lib/apt/lists/*
WORKDIR /opt/deps
COPY verify-node/package.json verify-node/package-lock.json ./
# No lifecycle script runs, and only the locked versions are installed.
RUN npm ci --ignore-scripts --no-audit --no-fund && npm cache clean --force
COPY common/ /opt/verify/
USER 65534:65534
WORKDIR /workspace
