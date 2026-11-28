"""Render a validated analysis as a single Telegram-ready PDF."""

import re
from functools import cache
from io import BytesIO
from pathlib import Path
from xml.sax.saxutils import escape

from reportlab.lib.colors import HexColor
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import KeepTogether, Paragraph, SimpleDocTemplate

from ai_knowledge_bot.ai import MODE_LABELS, AnalysisResult

_FONT_DIR = Path("/usr/share/fonts/truetype/dejavu")
_REGULAR = "DejaVuSans"
_BOLD = "DejaVuSans-Bold"
_TEXT = HexColor("#182230")
_MUTED = HexColor("#4B5D70")
_ACCENT = HexColor("#185B77")
_MARGIN = 20 * mm
TELEGRAM_SAFE_CHUNK = 3800


@cache
def _register_fonts() -> None:
    for name in (_REGULAR, _BOLD):
        pdfmetrics.registerFont(TTFont(name, str(_FONT_DIR / f"{name}.ttf")))


def _page_footer(canvas, document) -> None:
    canvas.setFont(_REGULAR, 9)
    canvas.setFillColor(_MUTED)
    canvas.drawString(_MARGIN, 12 * mm, "ВидеоЗнания")
    canvas.drawRightString(A4[0] - _MARGIN, 12 * mm, str(document.page))


def _plain_text(value: str) -> str:
    # Values may contain markup copied from video titles or subtitles.
    return escape(value).replace("\n", "<br/>")


def render_analysis_pdf(result: AnalysisResult, youtube_id: str) -> bytes:
    _register_fonts()
    body = ParagraphStyle("Body", fontName=_REGULAR, textColor=_TEXT, fontSize=11, leading=16, spaceAfter=7)
    title = ParagraphStyle("Title", parent=body, fontName=_BOLD, fontSize=21, leading=27, spaceAfter=16, keepWithNext=True)
    label = ParagraphStyle("Label", parent=body, fontName=_BOLD, textColor=_ACCENT, fontSize=9, leading=13, keepWithNext=True)
    heading = ParagraphStyle("Heading", parent=body, fontName=_BOLD, fontSize=14, leading=20, spaceBefore=12, keepWithNext=True)
    item_title = ParagraphStyle("Item title", parent=body, fontName=_BOLD, spaceBefore=5, spaceAfter=3, keepWithNext=True)
    bullet = ParagraphStyle("Bullet", parent=body, leftIndent=14, bulletIndent=0, bulletFontName=_REGULAR)
    note = ParagraphStyle("Note", parent=body, textColor=_MUTED, fontSize=9, leading=13)

    story = [
        Paragraph(MODE_LABELS[result.mode].upper(), label),
        Paragraph(_plain_text(result.video_title), title),
        Paragraph(_plain_text(result.summary), body),
    ]
    if result.takeaways:
        story.append(Paragraph("Основные выводы", heading))
        story.extend(Paragraph(_plain_text(text), bullet, bulletText="•") for text in result.takeaways)
    if result.knowledge_candidates:
        story.append(Paragraph("Практические находки", heading))
        for item in result.knowledge_candidates:
            item_name = item.title
            if item.video_start_sec is not None:
                minutes, seconds = divmod(item.video_start_sec, 60)
                item_name += f"  ·  {minutes:02d}:{seconds:02d}"
            finding = [Paragraph(_plain_text(item_name), item_title), Paragraph(_plain_text(item.body), body)]
            source_labels = {"transcript": "речь", "frame": "кадр и OCR", "both": "речь и кадр"}
            finding.append(Paragraph(
                f"Основание: {source_labels[item.source_basis]}; уверенность: {item.confidence}.", note
            ))
            if item.needs_verification:
                finding.append(Paragraph("Требуется проверка деталей.", note))
            story.append(KeepTogether(finding))
    if result.warnings:
        story.append(Paragraph("Что стоит проверить", heading))
        story.extend(Paragraph(_plain_text(text), bullet, bulletText="•") for text in result.warnings)
    if result.mode == "deep":
        story.append(Paragraph(
            "Основание каждой находки указано отдельно: речь, кадр/OCR или оба источника. "
            "Формулировки модели являются анализом источника, а не дословной расшифровкой.", note
        ))
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", youtube_id):
        story.append(Paragraph(
            f'<link href="https://youtu.be/{youtube_id}" color="#185B77"><u>Исходное видео на YouTube</u></link>',
            body,
        ))

    output = BytesIO()
    document = SimpleDocTemplate(
        output, pagesize=A4, title=result.video_title, author="ВидеоЗнания",
        leftMargin=_MARGIN, rightMargin=_MARGIN, topMargin=_MARGIN, bottomMargin=_MARGIN,
    )
    document.build(story, onFirstPage=_page_footer, onLaterPages=_page_footer)
    return output.getvalue()


def split_text(text: str, limit: int = TELEGRAM_SAFE_CHUNK) -> list[str]:
    """Split plain text on line boundaries to fit Telegram message limits."""
    chunks: list[str] = []
    current = ""
    for line in text.splitlines(keepends=True):
        if len(line) > limit:
            if current:
                chunks.append(current.rstrip())
                current = ""
            for offset in range(0, len(line), limit):
                chunks.append(line[offset : offset + limit].rstrip())
            continue
        if current and len(current) + len(line) > limit:
            chunks.append(current.rstrip())
            current = ""
        current += line
    if current:
        chunks.append(current.rstrip())
    return chunks or [""]
