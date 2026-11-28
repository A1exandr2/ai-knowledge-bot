import asyncio

from ai_knowledge_bot.db import Database
from ai_knowledge_bot.queue import JobQueue
from ai_knowledge_bot.worker import PermanentJobError, Worker


def test_worker_retries_transient_failure_once_then_succeeds(tmp_path):
    async def scenario():
        db = Database(tmp_path / "worker.sqlite3")
        db.initialize()
        queue = JobQueue(db)
        user_id = db.ensure_user(123)
        queue.enqueue(user_id, "abcdefghijk", "https://youtu.be/abcdefghijk", "quick")
        calls = 0
        stop = asyncio.Event()

        async def handler(job):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("temporary")
            stop.set()

        await Worker(queue, handler, poll_interval=0.001).run(stop)
        job = queue.list_jobs()[0]
        assert calls == 2
        assert job.status == "succeeded"
        assert job.attempts == 2
        db.close()

    asyncio.run(scenario())


def test_worker_does_not_retry_permanent_failure(tmp_path):
    async def scenario():
        db = Database(tmp_path / "worker.sqlite3")
        db.initialize()
        queue = JobQueue(db)
        user_id = db.ensure_user(123)
        queue.enqueue(user_id, "abcdefghijk", "https://youtu.be/abcdefghijk", "quick")
        calls = 0
        stop = asyncio.Event()

        async def handler(job):
            nonlocal calls
            calls += 1
            raise PermanentJobError("subtitles_unavailable")

        async def stop_after_finish():
            while queue.list_jobs()[0].status != "failed":
                await asyncio.sleep(0.001)
            stop.set()

        await asyncio.gather(Worker(queue, handler).run(stop), stop_after_finish())
        assert calls == 1
        assert queue.list_jobs()[0].status == "failed"
        db.close()

    asyncio.run(scenario())
