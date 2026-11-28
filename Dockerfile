FROM node:24-bookworm-slim AS codex-cli
ARG TARGETARCH
RUN set -eu; \
    case "$TARGETARCH" in \
        amd64) codex_platform_package='@openai/codex-linux-x64@npm:@openai/codex@0.172.0-linux-x64'; codex_platform_name='@openai/codex-linux-x64'; codex_platform_target='x86_64-unknown-linux-musl' ;; \
        arm64) codex_platform_package='@openai/codex-linux-arm64@npm:@openai/codex@0.172.0-linux-arm64'; codex_platform_name='@openai/codex-linux-arm64'; codex_platform_target='aarch64-unknown-linux-musl' ;; \
        *) echo "Unsupported Docker architecture for Codex CLI: $TARGETARCH" >&2; exit 1 ;; \
    esac; \
    npm install --prefix /opt/codex-package --no-save "$codex_platform_package"; \
    platform_vendor="/opt/codex-package/node_modules/$codex_platform_name/vendor"; \
    mkdir -p /opt/codex; \
    cp -R "$platform_vendor/." /opt/codex/; \
    codex_binary="/opt/codex/$codex_platform_target/bin/codex"; \
    test -x "$codex_binary"; \
    "$codex_binary" --version

FROM ghcr.io/getsops/sops:v3.13.3 AS sops

FROM python:3.12-slim
ARG TARGETARCH
ARG INSTALL_ASR=false

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 DATABASE_PATH=/data/bot.sqlite3 \
    WORK_DIR=/data/tmp CODEX_HOME=/run/codex AIKB_SKILLS_DIR=/app/skills
WORKDIR /app
COPY --from=codex-cli /opt/codex /opt/codex
COPY --from=codex-cli /usr/local/bin/node /usr/local/bin/node
RUN set -eu; \
    case "$TARGETARCH" in \
        amd64) codex_platform_target='x86_64-unknown-linux-musl' ;; \
        arm64) codex_platform_target='aarch64-unknown-linux-musl' ;; \
        *) echo "Unsupported Docker architecture for Codex CLI: $TARGETARCH" >&2; exit 1 ;; \
    esac; \
    ln -s "/opt/codex/$codex_platform_target/bin/codex" /usr/local/bin/codex; \
    test -x /usr/local/bin/codex; \
    codex --version; \
    node --version
COPY --from=sops /usr/local/bin/sops /usr/local/bin/sops
COPY pyproject.toml README.md ./
COPY src ./src
COPY skills ./skills
COPY scripts/container-entrypoint.sh scripts/run-decrypted.sh /usr/local/bin/
RUN apt-get update \
    && apt-get install -y --no-install-recommends gosu bubblewrap ca-certificates libstdc++6 libgcc-s1 fonts-dejavu-core ffmpeg tesseract-ocr tesseract-ocr-rus tesseract-ocr-eng \
    && rm -rf /var/lib/apt/lists/* \
    && bwrap --version \
    && if [ "$INSTALL_ASR" = "true" ]; then pip install --no-cache-dir '.[vision,asr]'; else pip install --no-cache-dir '.[vision]'; fi \
    && useradd --system --uid 10001 --create-home botuser \
    && mkdir -p /data/tmp /run/codex \
    && chown -R botuser:botuser /data /run/codex \
    && chmod 0755 /usr/local/bin/container-entrypoint.sh /usr/local/bin/run-decrypted.sh
ENTRYPOINT ["/usr/local/bin/container-entrypoint.sh"]
