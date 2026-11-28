import json
import os
import shutil
import stat
import subprocess

import pytest

from ai_knowledge_bot.auth import prepare_codex_auth


def test_sops_decrypted_codex_auth_is_written_restrictively_and_removed_from_env(monkeypatch, tmp_path):
    codex_home = tmp_path / "runtime-codex"
    secret_json = json.dumps({"access_token": "test-token"})
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setenv("CODEX_AUTH_JSON", secret_json)

    cleanup = prepare_codex_auth()

    auth_file = codex_home / "auth.json"
    assert cleanup is None
    assert json.loads(auth_file.read_text()) == {"access_token": "test-token"}
    assert stat.S_IMODE(auth_file.stat().st_mode) == 0o600
    assert "CODEX_AUTH_JSON" not in os.environ


def test_empty_optional_auth_is_ignored_for_mock_provider(monkeypatch):
    monkeypatch.setenv("CODEX_AUTH_JSON", "")

    assert prepare_codex_auth() is None
    assert "CODEX_AUTH_JSON" not in os.environ


@pytest.mark.skipif(not (shutil.which("sops") and shutil.which("age-keygen")), reason="requires SOPS and age")
def test_refreshed_credentials_survive_restart_and_a_new_import_takes_precedence(monkeypatch, tmp_path):
    from ai_knowledge_bot.auth import persist_codex_auth, restore_codex_auth

    key = tmp_path / "test-age-key"
    subprocess.run(["age-keygen", "-o", str(key)], check=True, capture_output=True)
    recipient = subprocess.check_output(["age-keygen", "-y", str(key)], text=True).strip()
    home = tmp_path / "runtime"
    cache = tmp_path / "codex.enc.json"
    monkeypatch.setenv("CODEX_HOME", str(home))
    monkeypatch.setenv("CODEX_AUTH_CACHE_PATH", str(cache))
    monkeypatch.setenv("CODEX_AUTH_AGE_RECIPIENT", recipient)
    monkeypatch.setenv("SOPS_AGE_KEY_FILE", str(key))

    seed = '{"access_token":"synthetic-initial"}'
    refreshed = '{"access_token":"synthetic-refreshed"}'
    replacement = '{"access_token":"synthetic-new-import"}'
    monkeypatch.setenv("CODEX_AUTH_JSON", seed)
    restore_codex_auth()
    prepare_codex_auth()
    auth_path = home / "auth.json"
    auth_path.write_text(refreshed)
    persist_codex_auth()
    assert stat.S_IMODE(cache.stat().st_mode) == 0o600
    assert "synthetic-refreshed" not in cache.read_text()

    shutil.rmtree(home)
    monkeypatch.setenv("CODEX_AUTH_JSON", seed)
    restore_codex_auth()
    prepare_codex_auth()
    assert json.loads(auth_path.read_text()) == json.loads(refreshed)

    shutil.rmtree(home)
    monkeypatch.setenv("CODEX_AUTH_JSON", replacement)
    restore_codex_auth()
    prepare_codex_auth()
    assert json.loads(auth_path.read_text()) == json.loads(replacement)
