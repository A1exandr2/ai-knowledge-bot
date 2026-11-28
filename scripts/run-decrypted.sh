#!/bin/sh
set -eu

unset SOPS_AGE_KEY_FILE SOPS_SECRETS_FILE
: "${BOT_TOKEN:?BOT_TOKEN must be supplied in the encrypted SOPS file}"
: "${ALLOWED_TELEGRAM_USER_ID:?ALLOWED_TELEGRAM_USER_ID must be supplied in the encrypted SOPS file}"
: "${AI_PROVIDER:?AI_PROVIDER must be supplied in the encrypted SOPS file}"
: "${CODEX_TIMEOUT_SEC:=240}"

AI_PROVIDER="$(printf '%s' "$AI_PROVIDER" | tr '[:upper:]' '[:lower:]')"
export AI_PROVIDER
case "$AI_PROVIDER" in
    codex)
        if [ -z "${CODEX_AUTH_JSON:-}" ]; then
            echo "CODEX_AUTH_JSON must be supplied encrypted with BOT_TOKEN when AI_PROVIDER=codex." >&2
            exit 2
        fi
        ;;
    mock)
        unset CODEX_AUTH_JSON
        ;;
    *)
        echo "AI_PROVIDER must be 'codex' or 'mock'." >&2
        exit 2
        ;;
esac
exec python -m ai_knowledge_bot
