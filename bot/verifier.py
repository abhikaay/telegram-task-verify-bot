from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime

from bot.models import ClickRecord, TaskItem, ensure_utc, utcnow
from bot.texts import TEXT_DEF_MAP, render_template

VALID_MEMBER_STATUSES = frozenset({"member", "administrator", "creator"})


@dataclass(frozen=True)
class TaskCheckResult:
    task: TaskItem
    passed: bool
    reason: str


def evaluate_link_task(
    task: TaskItem,
    click_record: ClickRecord | None,
    require_redirect_click: bool,
    now: datetime | None = None,
    not_opened_text: str | None = None,
    wait_more_template: str | None = None,
) -> TaskCheckResult:
    """Verify whether a user clicked and waited long enough for an external/bot link task."""
    current_time = ensure_utc(now) or utcnow()
    not_opened = not_opened_text or TEXT_DEF_MAP["not_opened_text"].default
    wait_tpl = wait_more_template or TEXT_DEF_MAP["wait_more_text"].default

    if click_record is None:
        return TaskCheckResult(
            task=task,
            passed=False,
            reason=not_opened,
        )

    if require_redirect_click:
        clicked_at = ensure_utc(click_record.clicked_at)
        if clicked_at is None:
            return TaskCheckResult(
                task=task,
                passed=False,
                reason=not_opened,
            )
        reference_time = clicked_at
    else:
        reference_time = ensure_utc(click_record.shown_at) or current_time

    elapsed = (current_time - reference_time).total_seconds()
    required = max(0, int(task.wait_seconds))
    if elapsed < required:
        remaining = math.ceil(required - elapsed)
        return TaskCheckResult(
            task=task,
            passed=False,
            reason=render_template(wait_tpl, seconds=remaining),
        )

    return TaskCheckResult(task=task, passed=True, reason="Completed")


def evaluate_channel_task(
    task: TaskItem,
    member_status: str | None,
    is_restricted_member: bool = False,
    error_note: str | None = None,
    not_joined_text: str | None = None,
) -> TaskCheckResult:
    """Verify Telegram channel/group membership status from getChatMember."""
    if error_note:
        return TaskCheckResult(
            task=task,
            passed=False,
            reason=error_note,
        )

    if member_status in VALID_MEMBER_STATUSES or (member_status == "restricted" and is_restricted_member):
        return TaskCheckResult(task=task, passed=True, reason="Joined")

    return TaskCheckResult(
        task=task,
        passed=False,
        reason=not_joined_text or TEXT_DEF_MAP["not_joined_text"].default,
    )
