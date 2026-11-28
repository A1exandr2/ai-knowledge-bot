import asyncio
import io
import zipfile

import pytest

from ai_knowledge_bot.exports import (
    generate_prompt_export,
    generate_skill_export,
    make_markdown_export,
    make_skill_zip,
    safe_filename,
    validate_skill_markdown,
)
from ai_knowledge_bot.knowledge import KnowledgeItem


def _item(**changes):
    values = {
        "id": "12345678123456781234567812345678", "title": "Docker Compose tips", "kind": "instruction",
        "body": "Use a healthcheck and pin versions.", "category": "docker-kubernetes", "tags": ("Docker",),
        "video_id": "abcdefghijk", "video_title": "Demo", "video_url": "https://youtu.be/abcdefghijk",
        "video_start_sec": 42, "video_end_sec": None, "source_basis": "combined", "confidence": "high",
        "needs_verification": False, "created_at": "2026-11-24T00:00:00+00:00",
        "updated_at": "2026-11-24T00:00:00+00:00", "favourite": False,
    }
    values.update(changes)
    return KnowledgeItem(**values)


class PromptProvider:
    async def generate_export(self, export_type, prompt):
        assert "Docker Compose tips" in prompt
        if export_type == "prompt":
            return {
                "title": "Улучшить Docker Compose",
                "content": "## Цель\n...\n## Контекст\n...\n## Что сделать\n...\n## Порядок действий\n...\n## Ограничения\n...\n## Ожидаемый результат\n...\n## Критерии успеха\n...",
            }
        return {
            "name": "docker-compose-review",
            "description": "Review Docker Compose configurations and propose safe improvements.",
            "instructions": "## Когда применять\n...\n## Порядок действий\n...\n## Ограничения\n...\n## Проверка результата\n...",
        }


def test_prompt_export_contains_practical_sections_and_source_context():
    artifact = asyncio.run(generate_prompt_export(PromptProvider(), _item(), "codex"))

    assert artifact.filename.endswith(".md")
    text = artifact.data.decode()
    assert "## Критерии успеха" in text
    assert "https://youtu.be/abcdefghijk?t=42" in text


def test_prompt_export_rejects_missing_required_sections():
    class InvalidProvider:
        async def generate_export(self, export_type, prompt):
            return {"title": "Prompt", "content": "Do the task."}

    with pytest.raises(ValueError, match="required sections"):
        asyncio.run(generate_prompt_export(InvalidProvider(), _item(), "chatgpt"))


def test_skill_export_has_valid_frontmatter_and_safe_name():
    artifact = asyncio.run(generate_skill_export(PromptProvider(), _item()))

    assert artifact.filename == "SKILL.md"
    name, description = validate_skill_markdown(artifact.data.decode())
    assert name == "docker-compose-review"
    assert description.startswith("Review Docker Compose")


def test_filename_and_markdown_export_cannot_escape_export_directory():
    assert "/" not in safe_filename("../../secrets.txt")
    assert ".." not in safe_filename("../../secrets.txt")
    artifact = make_markdown_export("../private", "# safe")
    assert artifact.filename.endswith(".md")
    assert "/" not in artifact.filename


def test_skill_zip_has_one_safe_root_and_rejects_path_traversal():
    content = make_skill_zip("docker-review", {"SKILL.md": b"---\nname: docker-review\n---\n"})
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        assert archive.namelist() == ["docker-review/SKILL.md"]
    with pytest.raises(ValueError):
        make_skill_zip("safe", {"../escape.sh": b"echo no"})


def test_generated_exports_reject_secret_like_content():
    class SecretProvider:
        async def generate_export(self, export_type, prompt):
            return {
                "title": "Leaked",
                "content": "## Цель\n...\n## Контекст\n...\n## Что сделать\n...\n## Порядок действий\n...\n## Ограничения\n...\n## Ожидаемый результат\n...\n## Критерии успеха\n\n ghp_abcdefghijklmnopqrstuvwxyz0123456789",
            }

    with pytest.raises(ValueError, match="sensitive data"):
        asyncio.run(generate_prompt_export(SecretProvider(), _item(), "codex"))
