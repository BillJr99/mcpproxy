FROM python:3.12-slim

WORKDIR /app

# Node.js (LTS) is needed to run npx-based MCP providers.
# git is needed by repository providers (clone + build before spawn).
RUN apt-get update && apt-get install -y --no-install-recommends \
        curl ca-certificates git \
    && curl -fsSL https://deb.nodesource.com/setup_lts.x | bash - \
    && apt-get install -y --no-install-recommends nodejs \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Install uv so that uvx-based MCP package providers work out of the box.
# uv installs its binaries to /root/.local/bin; add that to PATH.
RUN pip install --no-cache-dir uv
ENV PATH="/root/.local/bin:$PATH"

COPY server.py config.py process_runner.py builtin_tools.py tool_registry.py provider_status.py rest_provider.py oauth_bootstrap.py oauth_callback_relay.py catalog.py callback_forwarder.py code_auth.py device_code_auth.py colab_mcp_launcher.py ./
COPY frontend/ ./frontend/
COPY handlers/ ./handlers/

# tools/ is NOT baked in — supply at runtime via a volume mount.
# See docker-compose.yml and docker-compose.override.yml.

ENV MCP_TOOL_CONFIG_DIR=/app/tools
ENV MCP_ENV_FILE=/app/.env
ENV MCPPROXY_FILES_DIR=/app/files
ENV MCPPROXY_REPOS_DIR=/app/repos
ENV MCPPROXY_REST_AUTH_DIR=/app/.rest-auth

# Pin the pip / uv wheel caches to the persisted /root/.cache volume
# (see docker-compose.yml) so ephemeral containers reuse downloaded wheels
# across restarts instead of re-fetching them every startup.
ENV PIP_CACHE_DIR=/root/.cache/pip
ENV UV_CACHE_DIR=/root/.cache/uv

EXPOSE 8888 8889 8887

CMD ["python", "server.py"]
