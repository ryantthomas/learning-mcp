FROM python:3.13-slim

WORKDIR /app

# Dependency layer first, so editing source doesn't reinstall the world.
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir .

# THE IMPORTANT LINE: /data must be a persistent volume.
#
# All state — every topic, every element, the whole spaced-repetition schedule —
# is one SQLite file under LEARN_HOME. On a platform with an ephemeral
# filesystem, skipping the volume means every topic silently disappears on
# restart, and you won't notice until the day you come back to review.
ENV LEARN_HOME=/data
RUN useradd --create-home --uid 1000 learner \
    && mkdir -p /data \
    && chown learner:learner /data
VOLUME /data

# Serve HTTP on all interfaces; a container's loopback is not reachable.
# Binding 0.0.0.0 makes LEARNING_MCP_TOKEN mandatory — the server refuses to
# start without it. That is deliberate, not an inconvenience to work around.
ENV LEARNING_MCP_TRANSPORT=streamable-http \
    LEARNING_MCP_HOST=0.0.0.0 \
    LEARNING_MCP_PORT=8000
EXPOSE 8000

USER learner

CMD ["learning-mcp"]
