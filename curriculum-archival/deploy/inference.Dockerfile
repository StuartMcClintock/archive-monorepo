# Runs one provider's CLI for a subscription. Choose the provider with the build target.
# From ../images/pins.conf, through compose.yaml. No default, so that nothing is built on an unpinned image.
ARG NODE_IMAGE
FROM ${NODE_IMAGE} AS base
RUN apt-get update && apt-get install -y --no-install-recommends python3 ca-certificates && rm -rf /var/lib/apt/lists/*
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY services/common.py common.py
COPY services/inference inference
# A new volume copies the owner of this folder, so that the CLI can save its sign-in there.
RUN mkdir /login && chown 1000:1000 /login && chmod 700 /login
CMD ["python3", "inference/server.py"]

FROM base AS openai
ARG CODEX_VERSION=
RUN test -n "$CODEX_VERSION" || { echo "set CODEX_VERSION in .env (docs/llm-backends.md)" >&2; exit 1; }; \
    npm install -g "@openai/codex@${CODEX_VERSION}" && npm cache clean --force
# Owned by root, so nothing that runs in the container can change it.
COPY deploy/codex-requirements.toml /etc/codex/requirements.toml
USER 1000:1000

FROM base AS anthropic
ARG CLAUDE_CODE_VERSION=
RUN test -n "$CLAUDE_CODE_VERSION" || { echo "set CLAUDE_CODE_VERSION in .env (docs/llm-backends.md)" >&2; exit 1; }; \
    npm install -g "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" && npm cache clean --force
COPY deploy/claude-managed-settings.json /etc/claude-code/managed-settings.json
USER 1000:1000
