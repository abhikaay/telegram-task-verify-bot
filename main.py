from __future__ import annotations

import asyncio
import logging
import signal
from typing import Any

from aiohttp import web
from telegram.ext import Application

from bot.config import Config
from bot.handlers import register_handlers
from bot.storage import create_storage
from bot.web import create_web_app

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("main")


async def run_service() -> None:
    config = Config.from_env()
    storage = create_storage(config)
    await storage.init()
    logger.info("Storage initialized using backend: %s", storage.backend_name)

    ptb_app: Application[Any, Any, Any, Any, Any, Any] = (
        Application.builder().token(config.bot_token).updater(None).build()
    )
    register_handlers(ptb_app, config, storage)

    await ptb_app.initialize()
    await ptb_app.start()

    web_app = create_web_app(config=config, storage=storage, ptb_app=ptb_app)
    runner = web.AppRunner(web_app)
    await runner.setup()
    site = web.TCPSite(runner, host="0.0.0.0", port=config.port)
    await site.start()
    logger.info("Web service listening on http://0.0.0.0:%s", config.port)

    polling_task: asyncio.Task[None] | None = None
    if config.use_webhook:
        await ptb_app.bot.set_webhook(
            url=config.webhook_url,
            secret_token=config.webhook_secret or None,
            drop_pending_updates=False,
        )
        logger.info("Webhook registered at %s", config.webhook_url)
    else:
        await ptb_app.bot.delete_webhook(drop_pending_updates=False)
        logger.info("Starting local polling mode (no public webhook URL configured).")
        polling_task = asyncio.create_task(_run_polling_loop(ptb_app))

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    try:
        await stop_event.wait()
    finally:
        logger.info("Shutting down service...")
        if polling_task is not None:
            polling_task.cancel()
            try:
                await polling_task
            except asyncio.CancelledError:
                pass
        await runner.cleanup()
        await ptb_app.stop()
        await ptb_app.shutdown()
        await storage.close()


async def _run_polling_loop(ptb_app: Application[Any, Any, Any, Any, Any, Any]) -> None:
    """Lightweight polling loop when running locally without a webhook URL."""
    offset: int | None = None
    while True:
        try:
            updates = await ptb_app.bot.get_updates(offset=offset, timeout=30)
            for update in updates:
                offset = update.update_id + 1
                await ptb_app.process_update(update)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Error while polling Telegram updates")
            await asyncio.sleep(3)


if __name__ == "__main__":
    try:
        asyncio.run(run_service())
    except KeyboardInterrupt:
        pass
