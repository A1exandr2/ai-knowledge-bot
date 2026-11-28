import os
import subprocess


def test_make_help_lists_daily_commands():
    result = subprocess.run(
        ["make", "--no-print-directory", "help"],
        check=True,
        capture_output=True,
        text=True,
    )

    for target in (
        "setup", "secrets-edit", "secrets-check", "secrets-import-codex", "proxy-bridge", "build", "up", "down",
        "status", "logs", "resources", "test", "lint", "check", "compose-check", "skills-check", "backup",
    ):
        assert target in result.stdout


def test_resources_reports_stopped_worker_without_running_stats(tmp_path):
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    docker = fake_bin / "docker"
    docker.write_text("#!/bin/sh\nexit 0\n")
    docker.chmod(0o755)
    environment = os.environ | {"PATH": f"{fake_bin}:{os.environ['PATH']}"}

    result = subprocess.run(
        ["make", "--no-print-directory", "resources"],
        check=True,
        capture_output=True,
        text=True,
        env=environment,
    )

    assert "worker не запущен" in result.stdout


def test_resources_fails_clearly_when_docker_is_unavailable(tmp_path):
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    docker = fake_bin / "docker"
    docker.write_text("#!/bin/sh\necho 'daemon unavailable' >&2\nexit 1\n")
    docker.chmod(0o755)
    environment = os.environ | {"PATH": f"{fake_bin}:{os.environ['PATH']}"}

    result = subprocess.run(
        ["make", "--no-print-directory", "resources"],
        check=False,
        capture_output=True,
        text=True,
        env=environment,
    )

    assert result.returncode != 0
    assert "Не удалось получить состояние Docker" in result.stderr


def test_secrets_edit_uses_tmpfs_and_configured_editor(tmp_path):
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    age_key = tmp_path / "age-key"
    secrets = tmp_path / "secrets.enc.yaml"
    age_key.write_text("not a real key; sops is stubbed\n")
    secrets.write_text("encrypted placeholder\n")
    observed = tmp_path / "editor-settings"
    fake_sops = fake_bin / "sops"
    fake_sops.write_text(
        "#!/bin/sh\n"
        "printf '%s|%s|%s' \"$EDITOR\" \"${SOPS_EDITOR-}\" \"$TMPDIR\" > \"$OBSERVED\"\n"
    )
    fake_sops.chmod(0o755)
    environment = os.environ | {
        "PATH": f"{fake_bin}:{os.environ['PATH']}",
        "OBSERVED": str(observed),
    }

    result = subprocess.run(
        ["make", "--no-print-directory", f"AGE_KEY_FILE={age_key}", f"SECRETS_FILE={secrets}", "secrets-edit"],
        check=True,
        capture_output=True,
        text=True,
        env=environment,
    )

    assert result.returncode == 0
    assert observed.read_text() == "nano --ignorerc|nano --ignorerc|/dev/shm"
