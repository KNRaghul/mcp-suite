# MCP Suite: one image, four servers, served over streamable HTTP.
#
#   docker build -t mcp-suite .
#   docker run --rm -p 8103:8103 -e MCP_AUTH_TOKEN=change-me \
#       -e LOCAL_BATCH_BASE_URL=http://host.docker.internal:11434 mcp-suite mcp-local-batch
#   docker run --rm -p 8102:8102 -e MCP_AUTH_TOKEN=change-me -v handoff:/data mcp-suite \
#       mcp-privacy-handoff --mode cloud
#   docker run --rm -p 8104:8104 -e MCP_AUTH_TOKEN=change-me -v "$PWD/shop.db:/data/shop.db:ro" \
#       mcp-suite mcp-sql-guard --dsn /data/shop.db
#
# Inside the container the servers bind 0.0.0.0, so set MCP_AUTH_TOKEN. Without it, the
# servers log a warning, and privacy_handoff --mode local refuses to start.
FROM python:3.15-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.11 /uv /usr/local/bin/uv
WORKDIR /src
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN uv venv /opt/venv && uv pip install --python /opt/venv/bin/python ".[encryption,postgres,mysql]"

FROM python:3.15-slim
RUN useradd --create-home --uid 10001 mcp && mkdir -p /data && chown mcp /data
COPY --from=build /opt/venv /opt/venv
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
ENV PATH="/opt/venv/bin:$PATH" \
    MCP_SUITE_HOME=/data \
    PYTHONUNBUFFERED=1
USER mcp
VOLUME ["/data"]
EXPOSE 8101 8102 8103 8104
ENTRYPOINT ["docker-entrypoint.sh"]
CMD ["mcp-local-batch"]
