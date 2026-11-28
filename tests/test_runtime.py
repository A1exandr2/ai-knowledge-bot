import asyncio
import threading

from ai_knowledge_bot.runtime import run_blocking


def test_run_blocking_returns_value_from_background_thread():
    main_thread = threading.get_ident()

    async def scenario():
        return await run_blocking(lambda: threading.get_ident())

    assert asyncio.run(scenario()) != main_thread
