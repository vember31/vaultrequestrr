FROM python:3.12-slim

LABEL org.opencontainers.image.source="https://github.com/vancityactivist/vaultrequestrr" \
      org.opencontainers.image.description="Discord bot that requests media via Seerr with self-service Plex account linking" \
      org.opencontainers.image.licenses="MIT"

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY vaultrequestrr ./vaultrequestrr

# Version shown in Discord embed footers (set by the publish workflow).
ARG APP_VERSION=
ENV APP_VERSION=${APP_VERSION}

# SQLite fallback. Set DATABASE_URL (postgresql://...) to run stateless and
# avoid mounting a volume at all. No VOLUME is declared here so Kubernetes
# does not create an anonymous Docker volume when a PVC is not supplied.
ENV DATABASE_PATH=/data/vaultrequestrr.sqlite3

# Admin dashboard (only active when WEB_PASSWORD or WEB_AUTH_DISABLED is set).
EXPOSE 5056

CMD ["python", "-m", "vaultrequestrr"]
