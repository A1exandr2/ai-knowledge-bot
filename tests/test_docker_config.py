from pathlib import Path

ROOT = Path(__file__).parents[1]


def test_main_image_installs_vision_without_asr_by_default():
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")

    assert "INSTALL_ASR=false" in dockerfile
    assert "'.[vision]'" in dockerfile
    assert "'.[vision,asr]'" in dockerfile
    assert "'.[media]'" not in dockerfile
    assert "WHISPER_MODEL_DIR" not in dockerfile


def test_dockerignore_excludes_runtime_media_models_and_secrets():
    dockerignore = (ROOT / ".dockerignore").read_text(encoding="utf-8")

    for pattern in (
        "secrets.enc.yaml", "*.key", "*.pem", "keys.txt", "data/", "models/", "cache/",
        "*.mp4", "*.vtt", "*.sqlite3",
    ):
        assert pattern in dockerignore


def test_dockerignore_excludes_private_plans_and_keeps_all_build_inputs():
    dockerignore = (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    excluded = {line.strip().rstrip("/") for line in dockerignore if line and not line.startswith("#")}

    for path in ("docs", "tests", "infra", "assets", "AGENTS.md", "AI_Knowledge_Bot_TZ_Codex_Roadmap.md"):
        assert path in excluded
    for path in ("README.md", "pyproject.toml", "src", "skills", "scripts"):
        assert path not in excluded

    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    for copy_input in ("README.md", "pyproject.toml", "src", "skills", "scripts/container-entrypoint.sh", "scripts/run-decrypted.sh"):
        assert copy_input in dockerfile


def test_gitignore_keeps_project_code_and_hides_original_plans_and_user_data():
    gitignore = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    patterns = {line.strip() for line in gitignore if line and not line.startswith("#")}

    for pattern in (
        "/AI_Knowledge_Bot_TZ_Codex_Roadmap.md", "/docs/PROJECT_SPECIFICATION.md", "/docs/superpowers/",
        "secrets.enc.yaml", "backups/", "*.sqlite3", "*.age", "*.tfstate", "*.tfvars",
    ):
        assert pattern in patterns
    for pattern in ("src/", "tests/", "skills/", "docs/", "scripts/", "compose.yaml", "Dockerfile"):
        assert pattern not in patterns
