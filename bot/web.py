from __future__ import annotations

import html
import logging
from typing import Any

from aiohttp import web
from telegram import Update
from telegram.ext import Application

from bot.config import Config
from bot.storage import StorageBackend

logger = logging.getLogger(__name__)

_BOT_USER_AGENT_MARKERS = (
    "telegrambot",
    "twitterbot",
    "whatsapp",
    "facebookexternalhit",
    "discordbot",
    "slackbot",
    "linkedinbot",
    "googlebot",
    "bingbot",
    "yandex",
    "curl/",
    "python-requests",
)


def _is_preview_crawler(user_agent: str) -> bool:
    ua = user_agent.lower()
    return any(marker in ua for marker in _BOT_USER_AGENT_MARKERS)


def create_web_app(
    config: Config,
    storage: StorageBackend,
    ptb_app: Application[Any, Any, Any, Any, Any, Any],
) -> web.Application:
    app = web.Application()

    async def handle_health(_request: web.Request) -> web.Response:
        return web.json_response(
            {
                "status": "ok",
                "database": storage.backend_name,
                "mode": "webhook" if config.use_webhook else "polling",
            }
        )

    async def handle_go_head(_request: web.Request) -> web.Response:
        return web.Response(status=200)

    async def handle_go(request: web.Request) -> web.Response:
        token = request.match_info.get("token", "").strip()
        if not token:
            return web.Response(status=404, text="Missing link token.")

        user_agent = request.headers.get("User-Agent", "")
        if _is_preview_crawler(user_agent):
            return web.Response(
                status=200,
                content_type="text/html",
                text="<!doctype html><html><head><title>Task Redirect</title></head><body>Redirecting...</body></html>",
            )

        record = await storage.record_click_hit(token)
        if record is None:
            return web.Response(
                status=404,
                content_type="text/html",
                text=(
                    "<!doctype html><html><body style='font-family:sans-serif;padding:24px;'>"
                    "<h3>Link not found or expired</h3>"
                    "<p>Please go back to the Telegram bot and open the link again.</p>"
                    "</body></html>"
                ),
            )

        safe_url = html.escape(record.target_url, quote=True)
        headers = {
            "Location": record.target_url,
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
        }
        body = (
            "<!doctype html><html><head>"
            f'<meta http-equiv="refresh" content="0;url={safe_url}">'
            "<title>Opening Task...</title></head>"
            "<body style='font-family:sans-serif;padding:24px;'>"
            f'<p>Redirecting to task... <a href="{safe_url}">Tap here if not redirected</a>.</p>'
            "</body></html>"
        )
        return web.Response(status=302, headers=headers, content_type="text/html", text=body)

    async def handle_webhook(request: web.Request) -> web.Response:
        if config.webhook_secret:
            received_secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
            if received_secret != config.webhook_secret:
                logger.warning("Rejected webhook request with invalid secret token.")
                return web.Response(status=403, text="Forbidden")

        try:
            payload = await request.json()
        except Exception:
            return web.Response(status=400, text="Invalid JSON")

        try:
            update = Update.de_json(payload, ptb_app.bot)
            if update is not None:
                await ptb_app.process_update(update)
        except Exception:
            logger.exception("Failed to process Telegram webhook update")

        return web.Response(status=200, text="ok")

    app.router.add_get("/", handle_health)
    app.router.add_get("/health", handle_health)
    app.router.add_route("HEAD", "/go/{token}", handle_go_head)
    app.router.add_get("/go/{token}", handle_go)
    app.router.add_post("/webhook", handle_webhook)
    return app
