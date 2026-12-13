FROM python:3.12-slim

# The app runs as a non-root user whose uid/gid match the owner of the bind-mounted repo (/workspace, compose
# `.:/workspace`), so what it writes there (.models, data/agent, data/mcp, data/index, logs/, eval results) stays
# owned by the host user. Another host uid: docker compose build --build-arg UID=$(id -u) --build-arg GID=$(id -g)
ARG UID=1000
ARG GID=1000

WORKDIR /workspace

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1

# tiktoken's download cache (cl100k_base) next to the embedding / reranker cache in the bind-mounted .models
# (gitignored): writable by the app user, kept across container rebuilds, read offline by `make test-nonet`
ENV TIKTOKEN_CACHE_DIR=/workspace/.models/tiktoken

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        build-essential \
        curl \
        git \
    && rm -rf /var/lib/apt/lists/*

RUN groupadd --gid "$GID" app \
    && useradd --uid "$UID" --gid "$GID" --create-home --shell /bin/bash app \
    && chown app:app /workspace

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY --chown=app:app . .

USER app

EXPOSE 8000

# One uvicorn process = one MCP subprocess (D15). The worker service overrides the command (arq).
CMD ["uvicorn", "api.app:app", "--host", "0.0.0.0", "--port", "8000"]
