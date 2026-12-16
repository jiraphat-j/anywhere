FROM python:3.12-slim

ARG INSTALL_CLOUDFLARED=true
ARG UID=1000
ARG GID=1000

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    git \
    ripgrep \
  && if [ "$INSTALL_CLOUDFLARED" = "true" ]; then \
       ARCH="$(dpkg --print-architecture)"; \
       case "$ARCH" in \
         amd64) CF_ARCH="amd64" ;; \
         arm64) CF_ARCH="arm64" ;; \
         *) CF_ARCH="" ;; \
       esac; \
       if [ -n "$CF_ARCH" ]; then \
         curl -fsSL "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-${CF_ARCH}" -o /usr/local/bin/cloudflared \
         && chmod +x /usr/local/bin/cloudflared; \
       fi; \
     fi \
  && rm -rf /var/lib/apt/lists/*

RUN groupadd -g "${GID}" anywhere \
  && useradd -m -u "${UID}" -g "${GID}" -s /bin/bash anywhere \
  && mkdir -p /workspace /var/lib/anywhere \
  && chown -R anywhere:anywhere /workspace /var/lib/anywhere

WORKDIR /opt/anywhere
COPY pyproject.toml README.md ./
COPY anywhere ./anywhere

ENV PYTHONPATH=/opt/anywhere
ENV PYTHONUNBUFFERED=1
ENV ANYWHERE_PORT=8787
ENV ANYWHERE_MODE=full
ENV ANYWHERE_STATE_DIR=/var/lib/anywhere

USER anywhere
WORKDIR /workspace
EXPOSE 8787

HEALTHCHECK --interval=15s --timeout=3s --start-period=5s --retries=3 \
  CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8787/health', timeout=2).read()"

ENTRYPOINT ["python3", "-m", "anywhere", "--headless", "--host", "0.0.0.0"]
