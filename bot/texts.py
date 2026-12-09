from __future__ import annotations

import html
import re
from dataclasses import dataclass


@dataclass(frozen=True)
class TextFieldDef:
    key: str
    title: str
    default: str
    placeholders: tuple[str, ...] = ()
    is_html: bool = True
    description: str = ""


TEXT_DEFINITIONS: tuple[TextFieldDef, ...] = (
    TextFieldDef(
        key="welcome_text",
        title="Welcome Message",
        default="👋 Welcome, {name}!\n\nOpen a shared task link to unlock its destination link.",
        placeholders=("{name}",),
        is_html=True,
        description="Shown when a regular user sends /start without a link.",
    ),
    TextFieldDef(
        key="help_text",
        title="User Help Message",
        default=(
            "Click a shared bot link, complete the listed tasks, and tap "
            "<b>✅ Verify &amp; Unlock</b> to receive your link."
        ),
        placeholders=("{name}",),
        is_html=True,
        description="Shown when a regular user sends /help.",
    ),
    TextFieldDef(
        key="invalid_link_text",
        title="Invalid / Expired Link",
        default="❌ This link is invalid or has been deleted.",
        placeholders=(),
        is_html=True,
        description="Shown when a user opens an unknown or deleted link.",
    ),
    TextFieldDef(
        key="locked_title",
        title="Locked Link Header",
        default="🔒 <b>{label}</b>",
        placeholders=("{label}",),
        is_html=True,
        description="Title line shown above tasks.",
    ),
    TextFieldDef(
        key="global_notice",
        title="Tasks Instruction Notice",
        default=(
            "Complete the task(s) below and follow the instructions, then return here and tap "
            "<b>✅ Verify &amp; Unlock</b>."
        ),
        placeholders=("{label}",),
        is_html=True,
        description="Instructions shown between the header and the task list.",
    ),
    TextFieldDef(
        key="verify_button_text",
        title="Verify Button Text",
        default="✅ Verify & Unlock",
        placeholders=(),
        is_html=False,
        description="Label on the verification button.",
    ),
    TextFieldDef(
        key="verify_fail_header",
        title="Incomplete Tasks Alert",
        default="⚠️ Complete all tasks first:",
        placeholders=(),
        is_html=False,
        description="First line of the popup alert when tasks are not done.",
    ),
    TextFieldDef(
        key="not_opened_text",
        title="Task Not Opened Error",
        default="Not opened yet. Tap the task button above first.",
        placeholders=(),
        is_html=False,
        description="Reason shown when user didn't click a link task.",
    ),
    TextFieldDef(
        key="wait_more_text",
        title="Wait Timer Error",
        default="Please complete the task and wait {seconds}s more.",
        placeholders=("{seconds}",),
        is_html=False,
        description="Reason shown when user clicks Verify too quickly.",
    ),
    TextFieldDef(
        key="not_joined_text",
        title="Channel Not Joined Error",
        default="You haven't joined yet. Join using the button above, then verify.",
        placeholders=(),
        is_html=False,
        description="Reason shown when user hasn't joined a channel task.",
    ),
    TextFieldDef(
        key="unlocked_text",
        title="Unlocked Message",
        default=(
            "🔓 <b>Unlocked: {label}</b>\n\n"
            "✅ All tasks completed!\n"
            "🔗 Tap below or open: {url}"
        ),
        placeholders=("{label}", "{url}"),
        is_html=True,
        description="Message shown once all tasks are verified.",
    ),
    TextFieldDef(
        key="unlocked_button_text",
        title="Unlocked Button Label",
        default="🔗 {label}",
        placeholders=("{label}",),
        is_html=False,
        description="Button text for the final destination URL.",
    ),
)

TEXT_DEF_MAP: dict[str, TextFieldDef] = {item.key: item for item in TEXT_DEFINITIONS}

_PLACEHOLDER_RE = re.compile(r"\{([a-zA-Z0-9_]+)\}")


def render_template(template: str, *, escape_html_values: bool = False, **values: object) -> str:
    """Safely substitute known `{key}` placeholders without failing on stray braces."""
    def _replace(match: re.Match[str]) -> str:
        key = match.group(1)
        if key not in values:
            return match.group(0)
        raw = str(values[key])
        return html.escape(raw) if escape_html_values else raw

    return _PLACEHOLDER_RE.sub(_replace, template)
