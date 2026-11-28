"""Run blocking adapters without blocking the asyncio event loop."""

import asyncio
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor

_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="aikb-io")


async def run_blocking[T](function: Callable[..., T], *args) -> T:
    """Offload sync I/O and poll the concurrent future from the active event loop."""
    future: Future[T] = _EXECUTOR.submit(function, *args)
    while not future.done():
        await asyncio.sleep(0.05)
    return future.result()


def shutdown_blocking_runner() -> None:
    _EXECUTOR.shutdown(wait=True, cancel_futures=True)
