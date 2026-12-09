from __future__ import annotations

import os
from dataclasses import dataclass

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover - optional in stdlib-only test env
    load_dotenv = None


def _parse_admin_ids(raw: str) -> frozenset[int]:
    ids: set[int] = set()
    for part in raw.split(","):
        cleaned = part.strip()
        if not cleaned:
            continue
        try:
            ids.add(int(cleaned))
        except ValueError as exc:
            raise ValueError(f"Invalid ADMIN_IDS entry: {cleaned!r}") from exc
    return frozenset(ids)


def _parse_bool(raw: str | None, default: bool = False) -> bool:
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _sanitize_mongodb_uri(raw: str) -> str:
    """Drop malformed empty-key query segments (e.g. '&=Cluster0') while preserving valid options."""
    uri = raw.strip()
    if not uri or "?" not in uri:
        return uri
    base, query = uri.split("?", 1)
    valid_parts = [
        part for part in query.split("&") if part and "=" in part and part.split("=", 1)[0].strip()
    ]
    return f"{base}?{'&'.join(valid_parts)}" if valid_parts else base


@dataclass(frozen=True)
class Config:
    bot_token: str
    admin_ids: frozenset[int]
    mongodb_uri: str
    mongodb_db_name: str
    sqlite_path: str
    webhook_base_url: str
    webhook_secret: str
    default_wait_seconds: int
    force_polling: bool
    port: int

    @property
    def use_webhook(self) -> bool:
        return bool(self.webhook_base_url) and not self.force_polling

    @property
    def webhook_url(self) -> str:
        return f"{self.webhook_base_url}/webhook" if self.webhook_base_url else ""

    @property
    def has_public_redirect(self) -> bool:
        return bool(self.webhook_base_url)

    def is_admin(self, user_id: int | None) -> bool:
        return user_id is not None and user_id in self.admin_ids

    @classmethod
    def from_env(cls) -> "Config":
        if load_dotenv is not None:
            load_dotenv()

        bot_token = os.getenv("BOT_TOKEN", "").strip()
        if not bot_token:
            raise ValueError("BOT_TOKEN environment variable is required.")

        admin_ids = _parse_admin_ids(os.getenv("ADMIN_IDS", ""))
        if not admin_ids:
            raise ValueError("ADMIN_IDS must contain at least one Telegram user ID.")

        # Render automatically sets RENDER_EXTERNAL_URL on Web Services.
        base_url = (
            os.getenv("WEBHOOK_BASE_URL", "").strip()
            or os.getenv("RENDER_EXTERNAL_URL", "").strip()
        ).rstrip("/")

        try:
            wait_seconds = max(0, int(os.getenv("DEFAULT_WAIT_SECONDS", "5").strip()))
        except ValueError:
            wait_seconds = 5

        try:
            port = int(os.getenv("PORT", "8080").strip())
        except ValueError:
            port = 8080

        return cls(
            bot_token=bot_token,
            admin_ids=admin_ids,
            mongodb_uri=_sanitize_mongodb_uri(os.getenv("MONGODB_URI", "")),
            mongodb_db_name=os.getenv("MONGODB_DB_NAME", "task_verify_bot").strip() or "task_verify_bot",
            sqlite_path=os.getenv("SQLITE_PATH", "data/bot.db").strip() or "data/bot.db",
            webhook_base_url=base_url,
            webhook_secret=os.getenv("WEBHOOK_SECRET", "").strip(),
            default_wait_seconds=wait_seconds,
            force_polling=_parse_bool(os.getenv("FORCE_POLLING"), default=False),
            port=port,
        )
