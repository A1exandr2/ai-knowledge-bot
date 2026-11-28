"""Single sequential worker loop with cooperative shutdown."""

import asyncio
import logging
from collections.abc import Awaitable, Callable

from ai_knowledge_bot.queue import Job, JobQueue

JobHandler = Callable[[Job], Awaitable[None]]
logger = logging.getLogger(__name__)


class PermanentJobError(Exception):
    def __init__(self, error_code: str):
        self.error_code = error_code
        super().__init__(error_code)


class Worker:
    def __init__(self, queue: JobQueue, handler: JobHandler, poll_interval: float = 1.0, max_attempts: int = 2):
        self.queue = queue
        self.handler = handler
        self.poll_interval = poll_interval
        self.max_attempts = max_attempts

    async def run(self, stop: asyncio.Event) -> None:
        self.queue.recover_interrupted(max_attempts=self.max_attempts)
        while not stop.is_set():
            job = self.queue.claim_next()
            if job is None:
                try:
                    await asyncio.wait_for(stop.wait(), timeout=self.poll_interval)
                except TimeoutError:
                    pass
                continue
            try:
                await self.handler(job)
            except PermanentJobError as exc:
                self.queue.finish(job.id, error_code=exc.error_code)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("job %s failed on attempt %s", job.id, job.attempts)
                if job.attempts < self.max_attempts:
                    self.queue.requeue(job.id)
                    try:
                        await asyncio.wait_for(stop.wait(), timeout=min(2 ** (job.attempts - 1), 8))
                    except TimeoutError:
                        pass
                else:
                    self.queue.finish(job.id, error_code="processing_failed")
            else:
                self.queue.finish(job.id)
