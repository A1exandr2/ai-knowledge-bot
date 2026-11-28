import asyncio

import pytest

from ai_knowledge_bot.ai import AnalysisResult, KnowledgeCandidate, MockAIProvider
from ai_knowledge_bot.db import Database
from ai_knowledge_bot.knowledge import KnowledgeRepository
from ai_knowledge_bot.media import SpeechTranscript, VideoFrame
from ai_knowledge_bot.processor import make_job_handler
from ai_knowledge_bot.queue import JobQueue
from ai_knowledge_bot.worker import PermanentJobError


class FakeSource:
    def fetch_transcript(self, url):
        return "[00:10] Demo transcript"


class FakeBot:
    def __init__(self):
        self.messages = []
        self.documents = []

    async def send_message(self, user_id, text):
        self.messages.append((user_id, text))

    async def send_pdf(self, chat_id, content, filename, caption, *, reply_markup=None):
        self.documents.append((chat_id, content, filename, caption, reply_markup))


def test_job_handler_delivers_one_pdf_after_progress_messages(tmp_path):
    async def scenario():
        db = Database(tmp_path / "processor.sqlite3")
        db.initialize()
        queue = JobQueue(db)
        user_id = db.ensure_user(123)
        queue.enqueue(user_id, "abcdefghijk", "https://youtu.be/abcdefghijk", "quick", title="Demo")
        job = queue.claim_next()
        bot = FakeBot()

        await make_job_handler(queue, FakeSource(), MockAIProvider(), bot, bot.send_pdf)(job)

        assert queue.list_jobs()[0].progress == "анализ текста"
        assert any("получаю субтитры" in message for _, message in bot.messages)
        assert len(bot.messages) == 2
        [(chat_id, content, filename, caption, _)] = bot.documents
        assert chat_id == 123
        assert filename == f"Разбор-{job.id}.pdf"
        assert content.startswith(b"%PDF-")
        assert "Быстрый" in caption
        assert "https://" not in caption
        db.close()

    asyncio.run(scenario())


def test_job_handler_marks_missing_subtitles_as_permanent(tmp_path):
    async def scenario():
        db = Database(tmp_path / "processor.sqlite3")
        db.initialize()
        queue = JobQueue(db)
        user_id = db.ensure_user(123)
        queue.enqueue(user_id, "abcdefghijk", "https://youtu.be/abcdefghijk", "deep")
        job = queue.claim_next()
        bot = FakeBot()

        class NoSubtitles:
            asr_calls = 0
            visual_calls = 0

            def fetch_transcript(self, url):
                raise LookupError("no subtitles")

            def fetch_transcript_or_asr(self, url, transcriber):
                self.asr_calls += 1
                raise AssertionError("ASR is disabled by default")

            def prepare_visual_context(self, url, analyzer):
                self.visual_calls += 1
                raise AssertionError("video must not be downloaded without subtitles")

        source = NoSubtitles()
        with pytest.raises(PermanentJobError):
            await make_job_handler(queue, source, MockAIProvider(), bot, bot.send_pdf)(job)
        assert any("субтитр" in message.lower() and "отключён" in message.lower() for _, message in bot.messages)
        assert source.asr_calls == 0
        assert source.visual_calls == 0
        assert bot.documents == []
        db.close()

    asyncio.run(scenario())


def test_job_handler_uses_asr_fallback_and_skips_visual_download_for_quick(tmp_path):
    async def scenario():
        db = Database(tmp_path / "asr.sqlite3")
        db.initialize()
        queue = JobQueue(db)
        user_id = db.ensure_user(123)
        queue.enqueue(user_id, "abcdefghijk", "https://youtu.be/abcdefghijk", "quick")
        job = queue.claim_next()
        bot = FakeBot()

        class Source:
            def __init__(self):
                self.asr_calls = 0
                self.visual_calls = 0

            def fetch_transcript_or_asr(self, url, transcriber):
                self.asr_calls += 1
                return SpeechTranscript("[00:01] локально распознано", "ru", 0.4)

            def prepare_visual_context(self, url, analyzer):
                self.visual_calls += 1
                raise AssertionError("quick mode must not download video")

        source = Source()
        await make_job_handler(queue, source, MockAIProvider(), bot, bot.send_pdf, object(), asr_enabled=True)(job)

        assert source.asr_calls == 1
        assert source.visual_calls == 0
        assert any("распозна" in text.lower() for _, text in bot.messages)
        db.close()

    asyncio.run(scenario())


def test_deep_job_combines_caption_and_ocr_frame_then_cleans_frames(tmp_path):
    async def scenario():
        db = Database(tmp_path / "deep.sqlite3")
        db.initialize()
        queue = JobQueue(db)
        user_id = db.ensure_user(123)
        queue.enqueue(user_id, "abcdefghijk", "https://youtu.be/abcdefghijk", "deep", title="Demo")
        job = queue.claim_next()
        bot = FakeBot()
        frame_dir = tmp_path / "aikb-frames-job"
        frame_dir.mkdir()
        image = frame_dir / "frame.jpg"
        image.write_bytes(b"frame")
        frame = VideoFrame(12, image, "docker compose up")

        class Source:
            def fetch_transcript(self, url):
                return "[00:12] Перезапускаем контейнер"

            def prepare_visual_context(self, url, analyzer, duration_sec):
                from ai_knowledge_bot.youtube import PreparedVisualContext

                return PreparedVisualContext(frame_dir, (frame,))

        class MultimodalProvider(MockAIProvider):
            def __init__(self):
                self.received = None

            async def analyze_multimodal(self, transcript, title, mode, frames):
                self.received = transcript, title, mode, frames
                return await self.analyze(transcript, title, mode)

        provider = MultimodalProvider()
        await make_job_handler(
            queue, Source(), provider, bot, bot.send_pdf, frame_analyzer=object()
        )(job)

        assert provider.received[0].startswith("[00:12] Перезапускаем контейнер")
        assert "[00:12] [OCR кадра: docker compose up]" in provider.received[0]
        assert provider.received[2] == "deep"
        assert provider.received[3] == (frame,)
        assert not frame_dir.exists()
        assert len(bot.documents) == 1
        db.close()

    asyncio.run(scenario())


def test_job_handler_stores_only_analysis_candidates_for_owner_selection(tmp_path):
    async def scenario():
        db = Database(tmp_path / "processor.sqlite3")
        db.initialize()
        queue = JobQueue(db)
        user_id = db.ensure_user(123)
        queue.enqueue(user_id, "abcdefghijk", "https://youtu.be/abcdefghijk", "quick", title="Demo")
        job = queue.claim_next()
        bot = FakeBot()
        repository = KnowledgeRepository(db)

        class Provider(MockAIProvider):
            async def analyze(self, transcript, title, mode):
                return AnalysisResult(
                    video_title=title, mode=mode, language="ru", summary="Краткий пересказ",
                    takeaways=("Первое", "Второе", "Третье"),
                    knowledge_candidates=(KnowledgeCandidate(
                        kind="command", title="Поиск логов", body='find . -name "*.log"',
                        video_start_sec=10, source_basis="transcript", confidence="high",
                        needs_verification=False,
                    ),),
                    suggested_exports=(), warnings=(),
                )

        await make_job_handler(
            queue, FakeSource(), Provider(), bot, bot.send_pdf, knowledge_repository=repository,
            findings_keyboard_factory=lambda value: f"findings:{value}",
        )(job)

        [candidate] = repository.list_temporary_candidates(job.id, 123)
        assert candidate.body == 'find . -name "*.log"'
        assert repository.list_knowledge(123) == ()
        stored = db.connection.execute(
            "SELECT findings_json FROM temporary_analyses WHERE job_id=?", (job.id,)
        ).fetchone()[0]
        assert "Demo transcript" not in stored
        assert bot.documents[0][4] == f"findings:{job.id}"
        db.close()

    asyncio.run(scenario())
