#!/usr/bin/env python3
"""Import host Codex CLI auth directly into the encrypted SOPS config."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path


def update_config(config: dict[str, object], auth_json: str) -> dict[str, object]:
    try:
        credentials = json.loads(auth_json)
    except json.JSONDecodeError as exc:
        raise ValueError("Codex auth must be a JSON object") from exc
    if not isinstance(credentials, dict):
        raise ValueError("Codex auth must be a JSON object")
    updated = dict(config)
    updated["CODEX_AUTH_JSON"] = json.dumps(credentials, separators=(",", ":"))
    updated["AI_PROVIDER"] = "codex"
    return updated


def _run(command: list[str], *, env: dict[str, str], input_text: str | None = None) -> str:
    try:
        result = subprocess.run(
            command,
            input=input_text,
            capture_output=True,
            text=True,
            check=True,
            env=env,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        raise RuntimeError("A required SOPS or age command failed.") from exc
    return result.stdout


def import_auth(auth_file: Path, secrets_file: Path, age_key_file: Path) -> None:
    auth_json = auth_file.read_text(encoding="utf-8")
    env = os.environ.copy()
    env["SOPS_AGE_KEY_FILE"] = str(age_key_file)
    decrypted = _run(["sops", "--decrypt", "--output-type", "json", str(secrets_file)], env=env)
    config = json.loads(decrypted)
    if not isinstance(config, dict):
        raise ValueError("SOPS config must be a JSON object")
    updated = update_config(config, auth_json)
    recipient = _run(["age-keygen", "-y", str(age_key_file)], env=env).strip()
    if not recipient.startswith("age1"):
        raise RuntimeError("Could not read the age recipient.")
    encryption_env = env | {"SOPS_AGE_RECIPIENTS": recipient}
    encrypted = _run(
        ["sops", "--encrypt", "--input-type", "json", "--output-type", "yaml", "/dev/stdin"],
        env=encryption_env,
        input_text=json.dumps(updated, separators=(",", ":")),
    )

    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=secrets_file.parent, prefix=".secrets-", suffix=".yaml", delete=False
        ) as temporary:
            temporary_path = Path(temporary.name)
            os.chmod(temporary_path, 0o600)
            temporary.write(encrypted)
        verified = json.loads(
            _run(["sops", "--decrypt", "--output-type", "json", str(temporary_path)], env=env)
        )
        if verified != updated:
            raise RuntimeError("Encrypted SOPS verification failed.")
        os.replace(temporary_path, secrets_file)
        temporary_path = None
        os.chmod(secrets_file, 0o600)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--auth-file", type=Path, required=True)
    parser.add_argument("--secrets-file", type=Path, required=True)
    parser.add_argument("--age-key-file", type=Path, required=True)
    args = parser.parse_args()
    try:
        import_auth(args.auth_file, args.secrets_file, args.age_key_file)
    except (OSError, ValueError, RuntimeError, json.JSONDecodeError):
        print("Codex auth import failed; secrets were not printed.", file=sys.stderr)
        return 2
    print("Codex CLI auth imported and SOPS encryption verified; secret values were not printed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
