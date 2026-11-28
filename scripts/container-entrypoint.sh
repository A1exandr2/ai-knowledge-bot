#!/bin/sh
set -eu

secrets_file="${SOPS_SECRETS_FILE:-/run/secrets.enc.yaml}"
if [ ! -f "$secrets_file" ] || [ ! -r "$secrets_file" ]; then
    echo "Encrypted SOPS secrets file is unavailable." >&2
    exit 2
fi
if [ ! -f "${SOPS_AGE_KEY_FILE:-}" ] || [ ! -r "$SOPS_AGE_KEY_FILE" ]; then
    echo "SOPS age identity file is unavailable." >&2
    exit 2
fi

export SOPS_AGE_KEY_FILE
exec sops exec-env --same-process "$secrets_file" "exec python -m ai_knowledge_bot.auth"
