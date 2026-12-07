# AgentCore Runtime runs linux/arm64; deepseek-harness-runtime-bin ships a manylinux_2_28_aarch64 wheel
# (bundled Node-based `dsh` executable, no system Node needed). Debian trixie glibc 2.41 satisfies 2.28.
# Three stages: `build` (uv resolves the locked deps into /app/.venv), `dsh-plugins` (Node, build only) and the
# runtime stage, which gets only the venv and the app. uv, pip and setuptools never reach the runtime image.
FROM public.ecr.aws/docker/library/python:3.12-slim-trixie AS build

# Pin uv (Trivy: uv<0.13.4 has GHSA-hq85-5cpj-mr62). Build stage only.
RUN pip install --no-cache-dir uv==0.13.12

ARG UV_DEFAULT_INDEX
ARG UV_INDEX

WORKDIR /app

ENV UV_COMPILE_BYTECODE=1 \
    UV_NO_PROGRESS=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_DEFAULT_INDEX=${UV_DEFAULT_INDEX} \
    UV_INDEX=${UV_INDEX}

# The venv links to /usr/local/bin/python3.12, which the runtime stage (same base image) also provides.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

# Build stage only (Node + pnpm never reach the runtime image): install the pinned DSH plugins
# (@loongsuite/dsh-plugin + lockfile-frozen deps, no lifecycle scripts) into a DSH home template.
FROM public.ecr.aws/docker/library/node:22-trixie-slim AS dsh-plugins
RUN npm install -g --ignore-scripts pnpm@10.28.2
COPY --from=build /app/.venv/lib/python3.12/site-packages/deepseek_harness_runtime/runtime/ /opt/dsh-runtime/
COPY dsh/plugin-profile/ /build/plugin-profile/
RUN sh /build/plugin-profile/install.sh /opt/dsh-runtime/deepseek-harness-sdk-runtime-linux-arm64 /opt/dsh-home-template \
    && chmod -R a+rX /opt/dsh-home-template

FROM public.ecr.aws/docker/library/python:3.12-slim-trixie

# Apply Debian security updates, then remove pip (and its vendored pkg_resources, which Trivy reports as
# setuptools) plus the ensurepip wheels: nothing at runtime installs packages.
RUN apt-get update && apt-get upgrade -y --no-install-recommends && rm -rf /var/lib/apt/lists/* \
    && python -m pip uninstall -y pip setuptools \
    && rm -rf /usr/local/lib/python3.12/ensurepip/_bundled \
    && useradd -m -u 1000 bedrock_agentcore

WORKDIR /app

ENV PYTHONUNBUFFERED=1 \
    DOCKER_CONTAINER=1 \
    PATH="/app/.venv/bin:$PATH" \
    AWS_REGION=us-east-1 \
    DSH_ROOT=/tmp/dsh

COPY --from=build /app/.venv /app/.venv

# Root-owned, read-only for the runtime user; main.py copies it into the writable DSH_HOME at startup.
COPY --from=dsh-plugins /opt/dsh-home-template /opt/dsh-home-template

# App code, DSH profile patches and the sample marketing dataset (copied to /tmp/dsh/workspace at startup).
COPY --chown=bedrock_agentcore:bedrock_agentcore main.py tracing.py plugin_tracing.py aws_creds.py cw_observability.py cw_metrics.py otel-switch.sh ./
COPY --chown=bedrock_agentcore:bedrock_agentcore dsh ./dsh
COPY --chown=bedrock_agentcore:bedrock_agentcore seed ./seed

USER bedrock_agentcore

# AgentCore Runtime service contract ports
# https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-service-contract.html
# 8080: HTTP Mode
EXPOSE 8080

# ADOT auto-instrumentation (aws-opentelemetry-distro) -> AgentCore Observability, configured by the OTEL_* env that
# AgentCore Runtime injects. otel-switch.sh drops `opentelemetry-instrument` when CW_OBSERVABILITY=off (=> plain
# `python -m main`, the pre-ADOT behaviour). Langfuse tracing is independent (TRACING_MODE, see README.md).
ENTRYPOINT ["/bin/sh", "/app/otel-switch.sh"]
CMD ["opentelemetry-instrument", "python", "-m", "main"]
