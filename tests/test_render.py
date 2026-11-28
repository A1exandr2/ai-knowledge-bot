import shutil
import subprocess

import pytest

from ai_knowledge_bot.ai import AnalysisResult, KnowledgeCandidate
from ai_knowledge_bot.render import render_analysis_pdf


@pytest.mark.skipif(not (shutil.which("pdftotext") and shutil.which("pdfinfo")), reason="requires Poppler")
def test_pdf_keeps_cyrillic_and_only_links_to_the_original_video(tmp_path):
    candidate = KnowledgeCandidate(
        "tip", "Разбор <практики>", '<link href="https://example.com">пример</link>',
        121, "transcript", "low", True,
    )
    result = AnalysisResult(
        "Русское видео & примеры", "quick", "ru", "Краткое содержание.",
        ("Первый вывод", "Второй вывод", "Третий вывод"), (candidate,), (), ("Проверьте название.",),
    )
    path = tmp_path / "report.pdf"
    path.write_bytes(render_analysis_pdf(result, "abcdefghijk"))
    text = subprocess.check_output(["pdftotext", str(path), "-"], text=True)
    urls = subprocess.check_output(["pdfinfo", "-url", str(path)], text=True)

    assert "Русское видео & примеры" in text
    assert "Разбор <практики>" in text
    assert "02:01" in text
    assert "Требуется проверка деталей." in text
    assert urls.count("https://youtu.be/abcdefghijk") == 1
    assert "?t=" not in urls
    assert "https://example.com" not in urls
