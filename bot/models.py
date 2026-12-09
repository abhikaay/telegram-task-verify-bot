from __future__ import annotations

import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import urlparse


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def ensure_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def generate_slug(length: int = 8) -> str:
    return secrets.token_urlsafe(length)[:length].replace("-", "a").replace("_", "b")


def generate_click_token() -> str:
    return secrets.token_urlsafe(12)


_DOMAIN_RE = re.compile(
    r"^(?:[a-zA-Z0-9-]+\.)+[a-zA-Z]{2,}(?::\d+)?(?:/[^\s]*)?$"
)

_BRAND_LABELS = {
    "youtube.com": "Here YouTube",
    "youtu.be": "Here YouTube",
    "instagram.com": "Here Instagram",
    "t.me": "Here Telegram Link",
    "telegram.me": "Here Telegram Link",
    "github.com": "Here GitHub",
    "drive.google.com": "Here Google Drive",
    "mega.nz": "Here MEGA Link",
    "mediafire.com": "Here MediaFire",
}


def normalize_url(raw: str) -> str | None:
    """Normalize a user-provided URL or bare domain like 'youtube.com' into an HTTP(S) URL."""
    text = raw.strip()
    if not text or " " in text or "\n" in text:
        return None

    if text.startswith(("http://", "https://")):
        parsed = urlparse(text)
        if parsed.netloc and "." in parsed.netloc:
            return text
        if parsed.netloc.startswith("localhost"):
            return text
        return None

    if _DOMAIN_RE.match(text):
        candidate = f"https://{text}"
        parsed = urlparse(candidate)
        if parsed.netloc:
            return candidate

    return None


def infer_label_from_url(url: str) -> str:
    """Generate a friendly default button label from a destination URL."""
    parsed = urlparse(url)
    host = (parsed.netloc or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if host.startswith("m."):
        host = host[2:]

    if host in _BRAND_LABELS:
        return _BRAND_LABELS[host]

    # Check suffix match for subdomains like music.youtube.com
    for domain, label in _BRAND_LABELS.items():
        if host.endswith("." + domain):
            return label

    if host:
        root = host.split(".")[0].capitalize()
        return f"Here {root}"
    return "Here Your Link"


def parse_label_and_url(text: str) -> tuple[str, str] | None:
    """
    Parse admin input like:
      - 'youtube.com' -> ('Here YouTube', 'https://youtube.com')
      - 'Here YouTube | youtube.com' -> ('Here YouTube', 'https://youtube.com')
      - 'My Video - https://youtu.be/abc' -> ('My Video', 'https://youtu.be/abc')
    """
    cleaned = text.strip()
    if not cleaned:
        return None

    if "|" in cleaned:
        left, right = cleaned.split("|", 1)
        url = normalize_url(right)
        if url:
            label = left.strip() or infer_label_from_url(url)
            return label, url
        url = normalize_url(left)
        if url:
            label = right.strip() or infer_label_from_url(url)
            return label, url
        return None

    if " - http" in cleaned:
        left, right = cleaned.split(" - ", 1)
        url = normalize_url(right)
        if url:
            label = left.strip() or infer_label_from_url(url)
            return label, url

    url = normalize_url(cleaned)
    if url:
        return infer_label_from_url(url), url

    return None


def parse_channel_input(raw: str) -> tuple[str | None, str | None]:
    """
    Parse channel identifier or invite link.
    Returns (chat_id, default_url).
    """
    val = raw.strip()
    if not val:
        return None, None

    if val.startswith("@") and len(val) > 1 and " " not in val:
        username = val[1:]
        return val, f"https://t.me/{username}"

    if val.lstrip("-").isdigit():
        return val, None

    url = normalize_url(val)
    if url:
        parsed = urlparse(url)
        host = parsed.netloc.lower()
        if host in {"t.me", "telegram.me", "www.t.me"}:
            path = parsed.path.strip("/")
            # Public channel username (not +invite or joinchat)
            if path and not path.startswith("+") and not path.startswith("joinchat/") and "/" not in path:
                return f"@{path}", url
        return None, url

    return None, None


@dataclass
class TaskItem:
    task_id: str
    task_type: str  # "link" or "channel"
    title: str
    url: str
    instruction: str
    chat_id: str | None = None
    wait_seconds: int = 5
    enabled: bool = True
    order: int = 0
    created_at: datetime | None = None


@dataclass
class LockedLink:
    slug: str
    label: str
    destination_url: str
    created_by: int
    unlock_count: int = 0
    created_at: datetime | None = None


@dataclass
class ClickRecord:
    token: str
    user_id: int
    slug: str
    task_id: str
    target_url: str
    shown_at: datetime
    clicked_at: datetime | None = None


@dataclass
class BotUser:
    user_id: int
    username: str | None = None
    first_name: str = ""
    is_blocked: bool = False
    joined_at: datetime | None = None
    last_seen_at: datetime | None = None
