"""Prepare SOPS-decrypted Codex credentials in a private runtime directory."""

import fcntl
import hashlib
import json
import os
import stat
import subprocess
import sys
import tempfile
from pathlib import Path


def _digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _sops(action: str, data: bytes, **environment: str) -> bytes:
    try:
        return subprocess.run(
            ["sops", action, "--input-type", "json", "--output-type", "json", "/dev/stdin"],
            input=data,
            capture_output=True,
            check=True,
            timeout=10,
            env={"PATH": "/usr/local/bin:" + os.defpath, **environment},
        ).stdout
    except (OSError, subprocess.SubprocessError):
        raise RuntimeError("SOPS could not process the Codex credential cache") from None


def restore_codex_auth() -> None:
    """Load a saved session only if it belongs to the currently imported login."""
    raw = os.getenv("CODEX_AUTH_JSON")
    cache_path = os.getenv("CODEX_AUTH_CACHE_PATH")
    if not raw or not cache_path:
        return
    seed = _digest(raw.encode())
    os.environ["CODEX_AUTH_SEED"] = seed
    try:
        fd = os.open(cache_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as file:
            if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                raise ValueError
            encrypted = file.read(1_000_001)
        if len(encrypted) > 1_000_000:
            raise ValueError
        cached = json.loads(_sops("--decrypt", encrypted, SOPS_AGE_KEY_FILE=os.environ["SOPS_AGE_KEY_FILE"]))
        if not isinstance(cached, dict):
            raise ValueError  # noqa: TRY004 -- malformed cache follows the recoverable fallback below
        if cached.get("seed") == seed:
            credentials = cached.get("credentials")
            if not isinstance(credentials, dict):
                raise ValueError
            os.environ["CODEX_AUTH_JSON"] = json.dumps(credentials)
    except FileNotFoundError:
        return
    except (KeyError, OSError, RuntimeError, ValueError):
        print("Could not restore Codex session from SOPS. Using the imported login.", file=sys.stderr)


def prepare_codex_auth() -> Path | None:
    """Consume CODEX_AUTH_JSON and persist it only in a protected runtime home."""
    raw = os.environ.pop("CODEX_AUTH_JSON", None)
    if raw is None or not raw.strip():
        return None
    credentials = json.loads(raw)
    if not isinstance(credentials, dict):
        raise TypeError("CODEX_AUTH_JSON must contain a JSON object")
    configured = os.getenv("CODEX_HOME")
    if configured:
        codex_home = Path(configured)
        codex_home.mkdir(mode=0o700, parents=True, exist_ok=True)
        cleanup = None
    else:
        shared_memory = Path("/dev/shm")
        base = shared_memory if shared_memory.is_dir() else Path(tempfile.gettempdir())
        codex_home = Path(tempfile.mkdtemp(prefix="aikb-codex-home-", dir=base))
        codex_home.chmod(0o700)
        cleanup = codex_home
        os.environ["CODEX_HOME"] = str(codex_home)
    auth_path = codex_home / "auth.json"
    descriptor = os.open(auth_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as auth_file:
        json.dump(credentials, auth_file)
    auth_path.chmod(0o600)
    seed = os.environ.pop("CODEX_AUTH_SEED", None)
    if seed:
        (codex_home / ".auth-state").write_text(f"{seed}\n{_digest(auth_path.read_bytes())}\n")
    return cleanup


def persist_codex_auth() -> None:
    """Encrypt credentials changed by Codex before writing them to the volume."""
    recipient = os.getenv("CODEX_AUTH_AGE_RECIPIENT")
    destination = os.getenv("CODEX_AUTH_CACHE_PATH")
    home = os.getenv("CODEX_HOME")
    if not (recipient and destination and home):
        return

    runtime = Path(home)
    state = runtime / ".auth-state"
    cache = Path(destination)
    with (runtime / ".auth-cache.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        seed, saved = state.read_text().splitlines()
        raw = (runtime / "auth.json").read_bytes()
        current = _digest(raw)
        if current == saved:
            return
        credentials = json.loads(raw)
        if not isinstance(credentials, dict):
            raise ValueError("Codex auth must be a JSON object")  # noqa: TRY004 -- importer API reports malformed input as ValueError
        encrypted = _sops(
            "--encrypt", json.dumps({"seed": seed, "credentials": credentials}).encode(),
            SOPS_AGE_RECIPIENTS=recipient,
        )
        with tempfile.NamedTemporaryFile(dir=cache.parent, prefix=".codex-auth-", delete=False) as file:
            temp_path = Path(file.name)
            try:
                file.write(encrypted)
                file.flush()
                os.fsync(file.fileno())
                os.replace(temp_path, cache)
            finally:
                temp_path.unlink(missing_ok=True)
        state.write_text(f"{seed}\n{current}\n")


if __name__ == "__main__":
    if os.getenv("AI_PROVIDER", "").lower() == "codex":
        restore_codex_auth()
    os.execvp("gosu", ["gosu", "botuser", "/usr/local/bin/run-decrypted.sh"])
