from __future__ import annotations

import asyncio
import html
import logging
from typing import Any

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    Update,
)
from telegram.constants import ParseMode
from telegram.error import Forbidden, RetryAfter, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

from bot.config import Config
from bot.models import (
    LockedLink,
    TaskItem,
    generate_slug,
    infer_label_from_url,
    normalize_url,
    parse_channel_input,
    parse_label_and_url,
)
from bot.storage import StorageBackend
from bot.texts import TEXT_DEF_MAP, TEXT_DEFINITIONS, render_template
from bot.verifier import evaluate_channel_task, evaluate_link_task

logger = logging.getLogger(__name__)

# Conversation states
(
    TASK_TYPE,
    TASK_TITLE,
    TASK_URL,
    TASK_CHANNEL_INVITE,
    TASK_INSTRUCTION,
    TASK_WAIT,
    LINK_URL,
    LINK_LABEL,
    EDIT_LABEL_TEXT,
    SET_NOTICE_TEXT,
    BROADCAST_MSG,
    BROADCAST_CONFIRM,
    TEXT_INPUT,
) = range(13)

DEFAULT_NOTICE = TEXT_DEF_MAP["global_notice"].default


def _bot_share_url(bot_username: str | None, slug: str) -> str:
    if bot_username:
        return f"https://t.me/{bot_username}?start={slug}"
    return f"/start {slug}"


def _admin_dashboard_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("➕ Add Task", callback_data="admin:addtask"),
                InlineKeyboardButton("📋 Manage Tasks", callback_data="admin:tasks"),
            ],
            [
                InlineKeyboardButton("🔗 Create Custom Link", callback_data="admin:newlink"),
                InlineKeyboardButton("📂 My Links", callback_data="admin:links"),
            ],
            [
                InlineKeyboardButton("📢 Broadcast", callback_data="admin:broadcast"),
                InlineKeyboardButton("📝 Customize Texts", callback_data="admin:texts"),
            ],
        ]
    )


def _link_created_keyboard(slug: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("✏️ Change Label", callback_data=f"editlabel:{slug}"),
                InlineKeyboardButton("👀 Preview", callback_data=f"preview:{slug}"),
            ],
            [
                InlineKeyboardButton("🗑 Delete Link", callback_data=f"dellink:{slug}"),
            ],
        ]
    )


class BotHandlers:
    def __init__(self, config: Config, storage: StorageBackend) -> None:
        self.config = config
        self.storage = storage

    def _is_admin(self, update: Update) -> bool:
        user = update.effective_user
        return user is not None and self.config.is_admin(user.id)

    async def _track_user(self, update: Update) -> None:
        user = update.effective_user
        if user is None or user.is_bot:
            return
        try:
            await self.storage.upsert_user(
                user_id=user.id,
                username=user.username,
                first_name=user.first_name or "",
            )
        except Exception:
            logger.exception("Failed to upsert user %s", user.id)

    async def _get_text(self, key: str, **values: object) -> str:
        field_def = TEXT_DEF_MAP[key]
        raw = await self.storage.get_setting(key, field_def.default)
        return render_template(raw, escape_html_values=field_def.is_html, **values)

    async def _send_admin_dashboard(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE, edit: bool = False
    ) -> None:
        stats = await self.storage.get_stats()
        bot_username = context.bot.username or "your_bot"
        text = (
            "🛠 <b>Admin Control Panel</b>\n\n"
            f"• Active Tasks: <b>{stats['tasks_enabled']}</b> / {stats['tasks_total']}\n"
            f"• Custom Links: <b>{stats['links_total']}</b>\n"
            f"• Total Unlocks: <b>{stats['total_unlocks']}</b>\n"
            f"• Users: <b>{stats.get('users_active', 0)}</b> active / {stats.get('users_total', 0)} total\n"
            f"• Storage: <code>{self.storage.backend_name}</code>\n\n"
            "💡 <b>Quick Tip:</b> Send any link directly to me "
            "(e.g. <code>youtube.com</code> or <code>Here YouTube | youtube.com</code>) "
            "to generate a locked link instantly!\n"
            f"Bot: @{html.escape(bot_username)}"
        )
        kb = _admin_dashboard_keyboard()
        if edit and update.callback_query:
            await update.callback_query.edit_message_text(
                text=text, reply_markup=kb, parse_mode=ParseMode.HTML
            )
        elif update.effective_message:
            await update.effective_message.reply_text(
                text=text, reply_markup=kb, parse_mode=ParseMode.HTML
            )

    async def _create_unique_slug(self) -> str:
        for _ in range(5):
            slug = generate_slug(8)
            if await self.storage.get_link(slug) is None:
                return slug
        return generate_slug(12)

    async def _build_locked_view(
        self, user_id: int, link: LockedLink
    ) -> tuple[str, InlineKeyboardMarkup]:
        tasks = await self.storage.list_tasks(enabled_only=True)
        if not tasks:
            text = await self._get_text(
                "unlocked_text", label=link.label, url=link.destination_url
            )
            btn_label = await self._get_text("unlocked_button_text", label=link.label)
            kb = InlineKeyboardMarkup(
                [[InlineKeyboardButton(btn_label, url=link.destination_url)]]
            )
            return text, kb

        locked_title = await self._get_text("locked_title", label=link.label)
        notice = await self._get_text("global_notice", label=link.label)
        verify_label = await self._get_text("verify_button_text")

        lines = [
            locked_title,
            "",
            notice,
            "",
        ]
        buttons: list[list[InlineKeyboardButton]] = []

        for idx, task in enumerate(tasks, start=1):
            lines.append(f"<b>{idx}. {html.escape(task.title)}</b>")
            if task.instruction:
                lines.append(f"   ↳ <i>{html.escape(task.instruction)}</i>")

            if task.task_type == "link":
                click_rec = await self.storage.get_or_create_click(
                    user_id=user_id,
                    slug=link.slug,
                    task_id=task.task_id,
                    target_url=task.url,
                )
                btn_url = (
                    f"{self.config.webhook_base_url}/go/{click_rec.token}"
                    if self.config.has_public_redirect
                    else task.url
                )
            else:
                btn_url = task.url

            buttons.append([InlineKeyboardButton(f"{idx}. {task.title}", url=btn_url)])

        buttons.append(
            [InlineKeyboardButton(verify_label, callback_data=f"verify:{link.slug}")]
        )
        return "\n".join(lines), InlineKeyboardMarkup(buttons)

    # ---------- User & Start Handlers ----------

    async def cmd_start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.effective_message or not update.effective_user:
            return
        await self._track_user(update)

        args = context.args or []
        if args:
            slug = args[0].strip()
            link = await self.storage.get_link(slug)
            if link is None:
                invalid_text = await self._get_text("invalid_link_text")
                await update.effective_message.reply_text(
                    invalid_text, parse_mode=ParseMode.HTML
                )
                return

            text, kb = await self._build_locked_view(update.effective_user.id, link)
            await update.effective_message.reply_text(
                text=text,
                reply_markup=kb,
                parse_mode=ParseMode.HTML,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
            return

        if self._is_admin(update):
            await self._send_admin_dashboard(update, context)
        else:
            name = update.effective_user.first_name or "there"
            welcome_text = await self._get_text("welcome_text", name=name)
            await update.effective_message.reply_text(
                welcome_text,
                parse_mode=ParseMode.HTML,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )

    async def cmd_help(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.effective_message or not update.effective_user:
            return
        await self._track_user(update)

        if self._is_admin(update):
            await update.effective_message.reply_text(
                "📖 <b>Admin Commands</b>\n\n"
                "• /admin — Open admin panel\n"
                "• /addtask — Add a task (bot link, website, or Telegram channel)\n"
                "• /tasks — Manage / enable / delete tasks\n"
                "• /newlink — Step-by-step custom link generator\n"
                "• /links — View recent custom links\n"
                "• /broadcast — Send a message/media to all bot users\n"
                "• /texts — Customize all bot texts &amp; buttons\n"
                "• /setnotice — Quick-edit tasks instruction notice\n"
                "• /cancel — Cancel current step\n\n"
                "💡 Or simply send a link like <code>youtube.com</code> or "
                "<code>Here YouTube | https://youtube.com</code> directly!",
                parse_mode=ParseMode.HTML,
            )
        else:
            name = update.effective_user.first_name or "there"
            help_text = await self._get_text("help_text", name=name)
            await update.effective_message.reply_text(
                help_text,
                parse_mode=ParseMode.HTML,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )

    async def cmd_admin(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_admin(update):
            if update.effective_message:
                await update.effective_message.reply_text("⛔ Admin only command.")
            return
        await self._track_user(update)
        await self._send_admin_dashboard(update, context)

    # ---------- Verification Callback ----------

    async def cb_verify(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        if not query or not update.effective_user:
            return
        await self._track_user(update)

        data = query.data or ""
        slug = data.split(":", 1)[1] if ":" in data else ""
        link = await self.storage.get_link(slug)
        if link is None:
            await query.answer("❌ Link not found or expired.", show_alert=True)
            return

        tasks = await self.storage.list_tasks(enabled_only=True)
        user_id = update.effective_user.id

        not_opened_text = await self._get_text("not_opened_text")
        wait_more_tpl = await self.storage.get_setting(
            "wait_more_text", TEXT_DEF_MAP["wait_more_text"].default
        )
        not_joined_text = await self._get_text("not_joined_text")

        results = []
        for task in tasks:
            if task.task_type == "channel" and task.chat_id:
                try:
                    member = await context.bot.get_chat_member(
                        chat_id=task.chat_id, user_id=user_id
                    )
                    res = evaluate_channel_task(
                        task=task,
                        member_status=member.status,
                        is_restricted_member=bool(getattr(member, "is_member", False)),
                        not_joined_text=not_joined_text,
                    )
                except TelegramError as exc:
                    msg = str(exc).lower()
                    if "user not found" in msg or "participant_id_invalid" in msg:
                        res = evaluate_channel_task(
                            task=task,
                            member_status="left",
                            not_joined_text=not_joined_text,
                        )
                    else:
                        logger.warning("getChatMember failed for %s: %s", task.chat_id, exc)
                        res = evaluate_channel_task(
                            task=task,
                            member_status=None,
                            error_note="Bot must be admin in that channel to verify membership.",
                        )
            else:
                click_rec = await self.storage.get_click_for_user_task(
                    user_id=user_id, slug=slug, task_id=task.task_id
                )
                res = evaluate_link_task(
                    task=task,
                    click_record=click_rec,
                    require_redirect_click=self.config.has_public_redirect,
                    not_opened_text=not_opened_text,
                    wait_more_template=wait_more_tpl,
                )
            results.append(res)

        failed = [r for r in results if not r.passed]
        if failed:
            fail_header = await self._get_text("verify_fail_header")
            alert_lines = [f"{fail_header}\n"]
            for r in results:
                icon = "✅" if r.passed else "❌"
                suffix = "" if r.passed else f" — {r.reason}"
                alert_lines.append(f"{icon} {r.task.title}{suffix}")
            alert_text = "\n".join(alert_lines)[:195]
            await query.answer(alert_text, show_alert=True)
            return

        await self.storage.increment_unlock_count(slug)
        await query.answer("✅ Verified!", show_alert=False)

        unlocked_text = await self._get_text(
            "unlocked_text", label=link.label, url=link.destination_url
        )
        unlocked_btn_label = await self._get_text("unlocked_button_text", label=link.label)
        unlocked_kb = InlineKeyboardMarkup(
            [[InlineKeyboardButton(unlocked_btn_label, url=link.destination_url)]]
        )
        await query.edit_message_text(
            text=unlocked_text,
            reply_markup=unlocked_kb,
            parse_mode=ParseMode.HTML,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )

    # ---------- Admin Quick URL Handler ----------

    async def handle_quick_url(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.effective_message or not update.effective_user:
            return
        if not self._is_admin(update):
            return

        raw = (update.effective_message.text or "").strip()
        parsed = parse_label_and_url(raw)
        if parsed is None:
            await update.effective_message.reply_text(
                "Send a valid link like <code>youtube.com</code> or "
                "<code>Here YouTube | https://youtube.com</code>, or use /admin.",
                parse_mode=ParseMode.HTML,
            )
            return

        label, destination_url = parsed
        slug = await self._create_unique_slug()
        link = LockedLink(
            slug=slug,
            label=label,
            destination_url=destination_url,
            created_by=update.effective_user.id,
        )
        await self.storage.create_link(link)

        share_url = _bot_share_url(context.bot.username, slug)
        await update.effective_message.reply_text(
            "✅ <b>Custom Link Generated!</b>\n\n"
            f"🏷 <b>Label:</b> {html.escape(label)}\n"
            f"🌐 <b>Destination:</b> {html.escape(destination_url)}\n"
            f"🔗 <b>Share Link:</b> <code>{html.escape(share_url)}</code>",
            reply_markup=_link_created_keyboard(slug),
            parse_mode=ParseMode.HTML,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )

    # ---------- Manage Tasks & Links ----------

    async def _render_tasks_text_and_kb(self) -> tuple[str, InlineKeyboardMarkup]:
        tasks = await self.storage.list_tasks(enabled_only=False)
        if not tasks:
            text = "📋 <b>Tasks</b>\n\nNo tasks added yet. Tap <b>➕ Add Task</b> to add one."
            kb = InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton("➕ Add Task", callback_data="admin:addtask")],
                    [InlineKeyboardButton("⬅️ Back", callback_data="admin:home")],
                ]
            )
            return text, kb

        lines = ["📋 <b>Configured Tasks</b>\n"]
        rows: list[list[InlineKeyboardButton]] = []
        for idx, t in enumerate(tasks, start=1):
            status = "🟢 ON" if t.enabled else "🔴 OFF"
            kind = "Channel" if t.task_type == "channel" else f"Link ({t.wait_seconds}s)"
            lines.append(
                f"{idx}. {status} <b>{html.escape(t.title)}</b> [{kind}]\n"
                f"   🔗 {html.escape(t.url)}\n"
                f"   📝 <i>{html.escape(t.instruction)}</i>"
            )
            toggle_label = f"⏸ Disable #{idx}" if t.enabled else f"▶️ Enable #{idx}"
            rows.append(
                [
                    InlineKeyboardButton(toggle_label, callback_data=f"toggletask:{t.task_id}"),
                    InlineKeyboardButton(f"🗑 Delete #{idx}", callback_data=f"deltask:{t.task_id}"),
                ]
            )

        rows.append([InlineKeyboardButton("➕ Add Task", callback_data="admin:addtask")])
        rows.append([InlineKeyboardButton("⬅️ Back", callback_data="admin:home")])
        return "\n".join(lines), InlineKeyboardMarkup(rows)

    async def cmd_tasks(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_admin(update):
            if update.effective_message:
                await update.effective_message.reply_text("⛔ Admin only command.")
            return
        text, kb = await self._render_tasks_text_and_kb()
        if update.effective_message:
            await update.effective_message.reply_text(
                text=text,
                reply_markup=kb,
                parse_mode=ParseMode.HTML,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )

    async def _render_links_text_and_kb(
        self, bot_username: str | None
    ) -> tuple[str, InlineKeyboardMarkup]:
        links = await self.storage.list_links(limit=10)
        if not links:
            text = "📂 <b>My Custom Links</b>\n\nNo links generated yet."
            kb = InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton("🔗 Create Custom Link", callback_data="admin:newlink")],
                    [InlineKeyboardButton("⬅️ Back", callback_data="admin:home")],
                ]
            )
            return text, kb

        lines = ["📂 <b>Recent Custom Links</b>\n"]
        rows: list[list[InlineKeyboardButton]] = []
        for idx, lk in enumerate(links, start=1):
            share_url = _bot_share_url(bot_username, lk.slug)
            lines.append(
                f"{idx}. <b>{html.escape(lk.label)}</b> (Unlocks: {lk.unlock_count})\n"
                f"   🔗 <code>{html.escape(share_url)}</code>\n"
                f"   🎯 {html.escape(lk.destination_url)}"
            )
            rows.append(
                [
                    InlineKeyboardButton(
                        f"✏️ Rename #{idx}", callback_data=f"editlabel:{lk.slug}"
                    ),
                    InlineKeyboardButton(f"🗑 Delete #{idx}", callback_data=f"dellink:{lk.slug}"),
                ]
            )
        rows.append([InlineKeyboardButton("⬅️ Back", callback_data="admin:home")])
        return "\n".join(lines), InlineKeyboardMarkup(rows)

    async def cmd_links(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_admin(update):
            if update.effective_message:
                await update.effective_message.reply_text("⛔ Admin only command.")
            return
        text, kb = await self._render_links_text_and_kb(context.bot.username)
        if update.effective_message:
            await update.effective_message.reply_text(
                text=text,
                reply_markup=kb,
                parse_mode=ParseMode.HTML,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )

    async def _render_texts_menu(self) -> tuple[str, InlineKeyboardMarkup]:
        lines = [
            "📝 <b>Customize Bot Texts</b>",
            "",
            "Tap any item below to view, edit, or reset it to default:",
        ]
        rows: list[list[InlineKeyboardButton]] = []
        row: list[InlineKeyboardButton] = []
        for field_def in TEXT_DEFINITIONS:
            stored = await self.storage.get_setting(field_def.key, "")
            badge = "✏️" if stored else "•"
            row.append(
                InlineKeyboardButton(
                    f"{badge} {field_def.title}", callback_data=f"textview:{field_def.key}"
                )
            )
            if len(row) == 2:
                rows.append(row)
                row = []
        if row:
            rows.append(row)
        rows.append([InlineKeyboardButton("⬅️ Back", callback_data="admin:home")])
        return "\n".join(lines), InlineKeyboardMarkup(rows)

    async def _render_text_detail(self, key: str) -> tuple[str, InlineKeyboardMarkup]:
        field_def = TEXT_DEF_MAP[key]
        current = await self.storage.get_setting(key, field_def.default)
        is_custom = (await self.storage.get_setting(key, "")) != ""
        placeholders = (
            ", ".join(f"<code>{p}</code>" for p in field_def.placeholders)
            if field_def.placeholders
            else "<i>None</i>"
        )
        status = "Custom" if is_custom else "Default"
        preview = current if field_def.is_html else html.escape(current)
        text = (
            f"📝 <b>{html.escape(field_def.title)}</b> (<code>{status}</code>)\n"
            f"<i>{html.escape(field_def.description)}</i>\n\n"
            f"<b>Placeholders:</b> {placeholders}\n\n"
            f"<b>Current Text:</b>\n{preview}"
        )
        kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("✏️ Edit Text", callback_data=f"textedit:{key}"),
                    InlineKeyboardButton("🔄 Reset Default", callback_data=f"textreset:{key}"),
                ],
                [InlineKeyboardButton("⬅️ Back to Texts", callback_data="admin:texts")],
            ]
        )
        return text, kb

    async def cmd_texts(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_admin(update):
            if update.effective_message:
                await update.effective_message.reply_text("⛔ Admin only command.")
            return
        text, kb = await self._render_texts_menu()
        if update.effective_message:
            await update.effective_message.reply_text(
                text=text,
                reply_markup=kb,
                parse_mode=ParseMode.HTML,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )

    async def cb_admin_actions(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        if not query or not update.effective_user:
            return
        if not self._is_admin(update):
            await query.answer("⛔ Admin only.", show_alert=True)
            return

        data = query.data or ""
        await query.answer()

        if data == "admin:home":
            await self._send_admin_dashboard(update, context, edit=True)
        elif data == "admin:tasks":
            text, kb = await self._render_tasks_text_and_kb()
            await query.edit_message_text(
                text=text,
                reply_markup=kb,
                parse_mode=ParseMode.HTML,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
        elif data == "admin:links":
            text, kb = await self._render_links_text_and_kb(context.bot.username)
            await query.edit_message_text(
                text=text,
                reply_markup=kb,
                parse_mode=ParseMode.HTML,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
        elif data == "admin:texts":
            text, kb = await self._render_texts_menu()
            await query.edit_message_text(
                text=text,
                reply_markup=kb,
                parse_mode=ParseMode.HTML,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
        elif data.startswith("textview:"):
            key = data.split(":", 1)[1]
            if key not in TEXT_DEF_MAP:
                return
            text, kb = await self._render_text_detail(key)
            await query.edit_message_text(
                text=text,
                reply_markup=kb,
                parse_mode=ParseMode.HTML,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
        elif data.startswith("textreset:"):
            key = data.split(":", 1)[1]
            if key not in TEXT_DEF_MAP:
                return
            await self.storage.delete_setting(key)
            text, kb = await self._render_text_detail(key)
            await query.edit_message_text(
                text=text,
                reply_markup=kb,
                parse_mode=ParseMode.HTML,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
        elif data.startswith("toggletask:"):
            task_id = data.split(":", 1)[1]
            await self.storage.toggle_task(task_id)
            text, kb = await self._render_tasks_text_and_kb()
            await query.edit_message_text(
                text=text,
                reply_markup=kb,
                parse_mode=ParseMode.HTML,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
        elif data.startswith("deltask:"):
            task_id = data.split(":", 1)[1]
            await self.storage.delete_task(task_id)
            text, kb = await self._render_tasks_text_and_kb()
            await query.edit_message_text(
                text=text,
                reply_markup=kb,
                parse_mode=ParseMode.HTML,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
        elif data.startswith("dellink:"):
            slug = data.split(":", 1)[1]
            await self.storage.delete_link(slug)
            text, kb = await self._render_links_text_and_kb(context.bot.username)
            await query.edit_message_text(
                text=text,
                reply_markup=kb,
                parse_mode=ParseMode.HTML,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
        elif data.startswith("preview:"):
            slug = data.split(":", 1)[1]
            link = await self.storage.get_link(slug)
            if not link:
                await query.message.reply_text("❌ Link not found.")
                return
            text, kb = await self._build_locked_view(update.effective_user.id, link)
            await query.message.reply_text(
                text=text,
                reply_markup=kb,
                parse_mode=ParseMode.HTML,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )

    # ---------- Conversation: Add Task (/addtask) ----------

    async def addtask_start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
        if not self._is_admin(update):
            if update.effective_message:
                await update.effective_message.reply_text("⛔ Admin only command.")
            return ConversationHandler.END

        kb = InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("🤖 Bot / Website Link", callback_data="tasktype:link")],
                [InlineKeyboardButton("📢 Telegram Channel / Group", callback_data="tasktype:channel")],
                [InlineKeyboardButton("❌ Cancel", callback_data="conv:cancel")],
            ]
        )
        msg_text = (
            "➕ <b>Add a New Task</b>\n\n"
            "Select what type of task users must complete:"
        )
        if update.callback_query:
            await update.callback_query.answer()
            await update.callback_query.message.reply_text(
                msg_text, reply_markup=kb, parse_mode=ParseMode.HTML
            )
        elif update.effective_message:
            await update.effective_message.reply_text(
                msg_text, reply_markup=kb, parse_mode=ParseMode.HTML
            )
        return TASK_TYPE

    async def addtask_type(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
        query = update.callback_query
        if not query:
            return ConversationHandler.END
        await query.answer()

        if query.data == "conv:cancel":
            await query.edit_message_text("❌ Cancelled.")
            return ConversationHandler.END

        task_type = "channel" if query.data == "tasktype:channel" else "link"
        context.user_data["new_task"] = {"task_type": task_type}
        await query.edit_message_text(
            "1️⃣ Send the <b>button title</b> users will see.\n"
            "Example: <code>🤖 Start Helper Bot</code> or <code>📢 Join Our Channel</code>\n\n"
            "Send /cancel anytime to abort.",
            parse_mode=ParseMode.HTML,
        )
        return TASK_TITLE

    async def addtask_title(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
        if not update.effective_message:
            return ConversationHandler.END
        title = (update.effective_message.text or "").strip()
        if not title:
            await update.effective_message.reply_text("Please send a non-empty title.")
            return TASK_TITLE

        context.user_data["new_task"]["title"] = title
        task_type = context.user_data["new_task"]["task_type"]
        if task_type == "channel":
            await update.effective_message.reply_text(
                "2️⃣ Send the Telegram channel/group <code>@username</code>, "
                "public link (<code>https://t.me/channel</code>), or numeric chat ID "
                "(<code>-100...</code>).\n\n"
                "⚠️ <i>Note: Add this bot as Admin in that channel/group so it can verify membership.</i>",
                parse_mode=ParseMode.HTML,
            )
        else:
            await update.effective_message.reply_text(
                "2️⃣ Send the <b>task URL</b> (another bot's link, YouTube, website, etc.).\n"
                "Example: <code>https://t.me/OtherBot?start=123</code>",
                parse_mode=ParseMode.HTML,
            )
        return TASK_URL

    async def addtask_url(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
        if not update.effective_message:
            return ConversationHandler.END
        raw = (update.effective_message.text or "").strip()
        task_data = context.user_data["new_task"]

        if task_data["task_type"] == "channel":
            chat_id, default_url = parse_channel_input(raw)
            if not chat_id:
                await update.effective_message.reply_text(
                    "Could not detect channel <code>@username</code> or numeric ID. "
                    "Please send e.g. <code>@MyChannel</code> or <code>-1001234567890</code>.",
                    parse_mode=ParseMode.HTML,
                )
                return TASK_URL
            task_data["chat_id"] = chat_id
            if default_url:
                task_data["url"] = default_url
            else:
                await update.effective_message.reply_text(
                    "Send the invite link for that private channel/group "
                    "(e.g. <code>https://t.me/+AbCdEfGh</code>):",
                    parse_mode=ParseMode.HTML,
                )
                return TASK_CHANNEL_INVITE
        else:
            url = normalize_url(raw)
            if not url:
                await update.effective_message.reply_text(
                    "Invalid URL. Please send a valid link like "
                    "<code>https://t.me/OtherBot</code> or <code>youtube.com</code>.",
                    parse_mode=ParseMode.HTML,
                )
                return TASK_URL
            task_data["chat_id"] = None
            task_data["url"] = url

        return await self._prompt_task_instruction(update)

    async def addtask_channel_invite(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> int:
        if not update.effective_message:
            return ConversationHandler.END
        url = normalize_url(update.effective_message.text or "")
        if not url:
            await update.effective_message.reply_text("Please send a valid invite URL.")
            return TASK_CHANNEL_INVITE
        context.user_data["new_task"]["url"] = url
        return await self._prompt_task_instruction(update)

    async def _prompt_task_instruction(self, update: Update) -> int:
        kb = InlineKeyboardMarkup(
            [[InlineKeyboardButton("⏭ Use Default Instruction", callback_data="taskinst:default")]]
        )
        if update.effective_message:
            await update.effective_message.reply_text(
                "3️⃣ Send the <b>instructions</b> for this task "
                "(what the user should do, e.g. <i>Open bot, press Start, then come back</i>):",
                reply_markup=kb,
                parse_mode=ParseMode.HTML,
            )
        return TASK_INSTRUCTION

    async def addtask_instruction_default(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> int:
        query = update.callback_query
        if not query:
            return ConversationHandler.END
        await query.answer()
        task_data = context.user_data["new_task"]
        if task_data["task_type"] == "channel":
            task_data["instruction"] = "Join this channel/group, then come back and tap Verify."
            return await self._save_new_task(update, context, wait_seconds=0)
        task_data["instruction"] = "Open this link, complete the step, then come back and tap Verify."
        return await self._prompt_wait_seconds(update)

    async def addtask_instruction_text(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> int:
        if not update.effective_message:
            return ConversationHandler.END
        inst = (update.effective_message.text or "").strip()
        task_data = context.user_data["new_task"]
        task_data["instruction"] = inst or "Complete this task, then tap Verify."
        if task_data["task_type"] == "channel":
            return await self._save_new_task(update, context, wait_seconds=0)
        return await self._prompt_wait_seconds(update)

    async def _prompt_wait_seconds(self, update: Update) -> int:
        kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("3s", callback_data="taskwait:3"),
                    InlineKeyboardButton("5s", callback_data="taskwait:5"),
                    InlineKeyboardButton("10s", callback_data="taskwait:10"),
                    InlineKeyboardButton("15s", callback_data="taskwait:15"),
                ]
            ]
        )
        text = (
            "4️⃣ How many seconds must the user wait after clicking the task link before verifying?\n"
            "Tap a button or send a number (e.g. <code>8</code>):"
        )
        if update.callback_query:
            await update.callback_query.edit_message_text(
                text=text, reply_markup=kb, parse_mode=ParseMode.HTML
            )
        elif update.effective_message:
            await update.effective_message.reply_text(
                text=text, reply_markup=kb, parse_mode=ParseMode.HTML
            )
        return TASK_WAIT

    async def addtask_wait_callback(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> int:
        query = update.callback_query
        if not query:
            return ConversationHandler.END
        await query.answer()
        secs = int((query.data or "taskwait:5").split(":", 1)[1])
        return await self._save_new_task(update, context, wait_seconds=secs)

    async def addtask_wait_text(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
        if not update.effective_message:
            return ConversationHandler.END
        raw = (update.effective_message.text or "").strip()
        try:
            secs = max(0, min(300, int(raw)))
        except ValueError:
            await update.effective_message.reply_text("Please send a valid number (0–300).")
            return TASK_WAIT
        return await self._save_new_task(update, context, wait_seconds=secs)

    async def _save_new_task(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE, wait_seconds: int
    ) -> int:
        data = context.user_data.pop("new_task", {})
        task = TaskItem(
            task_id=generate_slug(8),
            task_type=data["task_type"],
            title=data["title"],
            url=data["url"],
            instruction=data["instruction"],
            chat_id=data.get("chat_id"),
            wait_seconds=wait_seconds,
            enabled=True,
        )
        await self.storage.add_task(task)
        msg = (
            "✅ <b>Task Added!</b>\n\n"
            f"• Title: <b>{html.escape(task.title)}</b>\n"
            f"• Type: <code>{task.task_type}</code>\n"
            f"• URL: {html.escape(task.url)}\n"
            f"• Instruction: <i>{html.escape(task.instruction)}</i>"
        )
        if task.task_type == "link":
            msg += f"\n• Wait Timer: <b>{task.wait_seconds}s</b>"
        if update.callback_query:
            await update.callback_query.edit_message_text(
                text=msg,
                parse_mode=ParseMode.HTML,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
        elif update.effective_message:
            await update.effective_message.reply_text(
                text=msg,
                parse_mode=ParseMode.HTML,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
        return ConversationHandler.END

    # ---------- Conversation: New Custom Link (/newlink) ----------

    async def newlink_start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
        if not self._is_admin(update):
            if update.effective_message:
                await update.effective_message.reply_text("⛔ Admin only command.")
            return ConversationHandler.END

        msg = (
            "🔗 <b>Create Custom Locked Link</b>\n\n"
            "Send the <b>destination link</b> you want to lock (e.g. <code>youtube.com</code> "
            "or <code>https://youtube.com/watch?v=...</code>).\n\n"
            "Send /cancel to abort."
        )
        if update.callback_query:
            await update.callback_query.answer()
            await update.callback_query.message.reply_text(msg, parse_mode=ParseMode.HTML)
        elif update.effective_message:
            await update.effective_message.reply_text(msg, parse_mode=ParseMode.HTML)
        return LINK_URL

    async def newlink_url(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
        if not update.effective_message:
            return ConversationHandler.END
        url = normalize_url(update.effective_message.text or "")
        if not url:
            await update.effective_message.reply_text(
                "Invalid link. Please send a valid URL like <code>youtube.com</code>.",
                parse_mode=ParseMode.HTML,
            )
            return LINK_URL

        suggested = infer_label_from_url(url)
        context.user_data["new_link_url"] = url
        context.user_data["new_link_suggested"] = suggested
        kb = InlineKeyboardMarkup(
            [[InlineKeyboardButton(f"✅ Use: {suggested}", callback_data="linklabel:suggested")]]
        )
        await update.effective_message.reply_text(
            "🏷 Now send the <b>display name / button label</b> for this link "
            "(e.g. <code>Here YouTube</code>):",
            reply_markup=kb,
            parse_mode=ParseMode.HTML,
        )
        return LINK_LABEL

    async def newlink_label_suggested(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> int:
        query = update.callback_query
        if not query:
            return ConversationHandler.END
        await query.answer()
        label = context.user_data.get("new_link_suggested", "Here Your Link")
        return await self._finish_newlink(update, context, label)

    async def newlink_label_text(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> int:
        if not update.effective_message:
            return ConversationHandler.END
        label = (update.effective_message.text or "").strip()
        if not label:
            await update.effective_message.reply_text("Please send a non-empty label.")
            return LINK_LABEL
        return await self._finish_newlink(update, context, label)

    async def _finish_newlink(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE, label: str
    ) -> int:
        url = context.user_data.pop("new_link_url", "")
        context.user_data.pop("new_link_suggested", None)
        user_id = update.effective_user.id if update.effective_user else 0
        slug = await self._create_unique_slug()
        await self.storage.create_link(
            LockedLink(
                slug=slug,
                label=label,
                destination_url=url,
                created_by=user_id,
            )
        )
        share_url = _bot_share_url(context.bot.username, slug)
        msg = (
            "✅ <b>Custom Link Generated!</b>\n\n"
            f"🏷 <b>Label:</b> {html.escape(label)}\n"
            f"🌐 <b>Destination:</b> {html.escape(url)}\n"
            f"🔗 <b>Share Link:</b> <code>{html.escape(share_url)}</code>"
        )
        kb = _link_created_keyboard(slug)
        if update.callback_query:
            await update.callback_query.edit_message_text(
                text=msg,
                reply_markup=kb,
                parse_mode=ParseMode.HTML,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
        elif update.effective_message:
            await update.effective_message.reply_text(
                text=msg,
                reply_markup=kb,
                parse_mode=ParseMode.HTML,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
        return ConversationHandler.END

    # ---------- Conversation: Edit Link Label ----------

    async def editlabel_start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
        query = update.callback_query
        if not query or not self._is_admin(update):
            return ConversationHandler.END
        await query.answer()
        slug = (query.data or "").split(":", 1)[1]
        context.user_data["edit_label_slug"] = slug
        await query.message.reply_text(
            "✏️ Send the new label for this link (e.g. <code>Here YouTube</code>).\n"
            "Send /cancel to abort.",
            parse_mode=ParseMode.HTML,
        )
        return EDIT_LABEL_TEXT

    async def editlabel_save(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
        if not update.effective_message:
            return ConversationHandler.END
        new_label = (update.effective_message.text or "").strip()
        slug = context.user_data.pop("edit_label_slug", "")
        if not new_label or not slug:
            await update.effective_message.reply_text("Cancelled.")
            return ConversationHandler.END
        updated = await self.storage.update_link_label(slug, new_label)
        if updated:
            share_url = _bot_share_url(context.bot.username, slug)
            await update.effective_message.reply_text(
                f"✅ Label updated to <b>{html.escape(new_label)}</b>!\n"
                f"🔗 Share Link: <code>{html.escape(share_url)}</code>",
                parse_mode=ParseMode.HTML,
            )
        else:
            await update.effective_message.reply_text("❌ Link not found.")
        return ConversationHandler.END

    # ---------- Conversation: Set Notice ----------

    async def setnotice_start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
        if not self._is_admin(update):
            if update.effective_message:
                await update.effective_message.reply_text("⛔ Admin only command.")
            return ConversationHandler.END

        current = await self.storage.get_setting("global_notice", DEFAULT_NOTICE)
        msg = (
            "📝 <b>Set Instructions Notice</b>\n\n"
            f"Current notice:\n<i>{current}</i>\n\n"
            "Send the new instruction message users will see above the tasks (or /cancel):"
        )
        if update.callback_query:
            await update.callback_query.answer()
            await update.callback_query.message.reply_text(msg, parse_mode=ParseMode.HTML)
        elif update.effective_message:
            await update.effective_message.reply_text(msg, parse_mode=ParseMode.HTML)
        return SET_NOTICE_TEXT

    async def setnotice_save(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
        if not update.effective_message:
            return ConversationHandler.END
        raw_text = (update.effective_message.text or "").strip()
        if not raw_text:
            await update.effective_message.reply_text("Notice cannot be empty.")
            return SET_NOTICE_TEXT
        notice = update.effective_message.text_html or html.escape(raw_text)
        await self.storage.set_setting("global_notice", notice)
        await update.effective_message.reply_text("✅ Instructions notice updated!")
        return ConversationHandler.END

    # ---------- Conversation: Edit Custom Text ----------

    async def textedit_start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
        query = update.callback_query
        if not query or not self._is_admin(update):
            return ConversationHandler.END
        await query.answer()
        key = (query.data or "").split(":", 1)[1]
        field_def = TEXT_DEF_MAP.get(key)
        if field_def is None:
            return ConversationHandler.END

        context.user_data["edit_text_key"] = key
        placeholders = (
            ", ".join(f"<code>{p}</code>" for p in field_def.placeholders)
            if field_def.placeholders
            else "<i>None</i>"
        )
        fmt_hint = (
            "You can use Telegram bold/italic/code formatting."
            if field_def.is_html
            else "Plain text only (used inside buttons or alerts)."
        )
        await query.message.reply_text(
            f"✏️ <b>Editing: {html.escape(field_def.title)}</b>\n"
            f"Placeholders: {placeholders}\n"
            f"<i>{fmt_hint}</i>\n\n"
            "Send the new text now, or /cancel to abort:",
            parse_mode=ParseMode.HTML,
        )
        return TEXT_INPUT

    async def textedit_save(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
        if not update.effective_message:
            return ConversationHandler.END
        key = context.user_data.pop("edit_text_key", "")
        field_def = TEXT_DEF_MAP.get(key)
        if field_def is None:
            await update.effective_message.reply_text("❌ Unknown text field.")
            return ConversationHandler.END

        raw = (update.effective_message.text or "").strip()
        if not raw:
            context.user_data["edit_text_key"] = key
            await update.effective_message.reply_text("Text cannot be empty. Send again or /cancel:")
            return TEXT_INPUT

        value = (
            (update.effective_message.text_html or html.escape(raw))
            if field_def.is_html
            else raw
        )
        await self.storage.set_setting(key, value)
        text, kb = await self._render_text_detail(key)
        await update.effective_message.reply_text(
            f"✅ Updated <b>{html.escape(field_def.title)}</b>!\n\n{text}",
            reply_markup=kb,
            parse_mode=ParseMode.HTML,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
        return ConversationHandler.END

    # ---------- Conversation: Broadcast (/broadcast) ----------

    async def broadcast_start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
        if not self._is_admin(update):
            if update.effective_message:
                await update.effective_message.reply_text("⛔ Admin only command.")
            return ConversationHandler.END

        user_ids = await self.storage.list_active_user_ids()
        if not user_ids:
            msg = "📢 No active users recorded yet. Users are added automatically when they open the bot."
            if update.callback_query:
                await update.callback_query.answer()
                await update.callback_query.message.reply_text(msg)
            elif update.effective_message:
                await update.effective_message.reply_text(msg)
            return ConversationHandler.END

        prompt = (
            f"📢 <b>Broadcast Message</b>\n\n"
            f"Active recipients: <b>{len(user_ids)}</b>\n"
            "Send the message you want to broadcast (text, photo, video, document, or sticker).\n\n"
            "Send /cancel to abort."
        )
        if update.callback_query:
            await update.callback_query.answer()
            await update.callback_query.message.reply_text(prompt, parse_mode=ParseMode.HTML)
        elif update.effective_message:
            await update.effective_message.reply_text(prompt, parse_mode=ParseMode.HTML)
        return BROADCAST_MSG

    async def broadcast_receive(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
        if not update.effective_message or not update.effective_chat:
            return ConversationHandler.END

        user_ids = await self.storage.list_active_user_ids()
        context.user_data["broadcast_src_chat_id"] = update.effective_chat.id
        context.user_data["broadcast_src_msg_id"] = update.effective_message.message_id

        kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        f"✅ Send to {len(user_ids)} Users", callback_data="bcast:confirm"
                    )
                ],
                [InlineKeyboardButton("❌ Cancel", callback_data="bcast:cancel")],
            ]
        )
        await update.effective_message.reply_text(
            f"📣 Ready to broadcast this message to <b>{len(user_ids)}</b> active user(s)?",
            reply_markup=kb,
            parse_mode=ParseMode.HTML,
        )
        return BROADCAST_CONFIRM

    async def broadcast_confirm(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
        query = update.callback_query
        if not query:
            return ConversationHandler.END
        await query.answer()

        if query.data == "bcast:cancel":
            context.user_data.pop("broadcast_src_chat_id", None)
            context.user_data.pop("broadcast_src_msg_id", None)
            await query.edit_message_text("❌ Broadcast cancelled.")
            return ConversationHandler.END

        src_chat_id = context.user_data.pop("broadcast_src_chat_id", None)
        src_msg_id = context.user_data.pop("broadcast_src_msg_id", None)
        if not src_chat_id or not src_msg_id:
            await query.edit_message_text("❌ Broadcast message expired. Run /broadcast again.")
            return ConversationHandler.END

        user_ids = await self.storage.list_active_user_ids()
        total = len(user_ids)
        delivered = 0
        blocked = 0
        failed = 0

        await query.edit_message_text(f"⏳ Broadcasting to <b>{total}</b> user(s)...", parse_mode=ParseMode.HTML)

        for idx, uid in enumerate(user_ids, start=1):
            try:
                await context.bot.copy_message(
                    chat_id=uid,
                    from_chat_id=src_chat_id,
                    message_id=src_msg_id,
                )
                delivered += 1
            except RetryAfter as exc:
                await asyncio.sleep(float(exc.retry_after) + 0.5)
                try:
                    await context.bot.copy_message(
                        chat_id=uid,
                        from_chat_id=src_chat_id,
                        message_id=src_msg_id,
                    )
                    delivered += 1
                except Forbidden:
                    await self.storage.mark_user_blocked(uid, True)
                    blocked += 1
                except TelegramError:
                    failed += 1
            except Forbidden:
                await self.storage.mark_user_blocked(uid, True)
                blocked += 1
            except TelegramError as exc:
                msg = str(exc).lower()
                if "chat not found" in msg or "user is deactivated" in msg or "blocked" in msg:
                    await self.storage.mark_user_blocked(uid, True)
                    blocked += 1
                else:
                    logger.warning("Broadcast error for user %s: %s", uid, exc)
                    failed += 1

            if idx % 25 == 0 and idx < total:
                try:
                    await query.edit_message_text(
                        f"⏳ Broadcasting... {idx}/{total} (✅ {delivered}, 🚫 {blocked}, ❌ {failed})"
                    )
                except TelegramError:
                    pass

            await asyncio.sleep(0.05)

        await query.edit_message_text(
            "✅ <b>Broadcast Complete!</b>\n\n"
            f"• Total Targeted: <b>{total}</b>\n"
            f"• Delivered: <b>{delivered}</b>\n"
            f"• Blocked / Deactivated: <b>{blocked}</b>\n"
            f"• Other Errors: <b>{failed}</b>",
            parse_mode=ParseMode.HTML,
        )
        return ConversationHandler.END

    async def conv_cancel(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
        context.user_data.clear()
        if update.effective_message:
            await update.effective_message.reply_text("❌ Cancelled.")
        return ConversationHandler.END


def register_handlers(
    ptb_app: Application[Any, Any, Any, Any, Any, Any],
    config: Config,
    storage: StorageBackend,
) -> None:
    handlers = BotHandlers(config=config, storage=storage)

    addtask_conv = ConversationHandler(
        entry_points=[
            CommandHandler("addtask", handlers.addtask_start),
            CallbackQueryHandler(handlers.addtask_start, pattern=r"^admin:addtask$"),
        ],
        states={
            TASK_TYPE: [
                CallbackQueryHandler(
                    handlers.addtask_type, pattern=r"^(tasktype:(link|channel)|conv:cancel)$"
                )
            ],
            TASK_TITLE: [MessageHandler(filters.TEXT & ~filters.COMMAND, handlers.addtask_title)],
            TASK_URL: [MessageHandler(filters.TEXT & ~filters.COMMAND, handlers.addtask_url)],
            TASK_CHANNEL_INVITE: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, handlers.addtask_channel_invite)
            ],
            TASK_INSTRUCTION: [
                CallbackQueryHandler(
                    handlers.addtask_instruction_default, pattern=r"^taskinst:default$"
                ),
                MessageHandler(filters.TEXT & ~filters.COMMAND, handlers.addtask_instruction_text),
            ],
            TASK_WAIT: [
                CallbackQueryHandler(handlers.addtask_wait_callback, pattern=r"^taskwait:\d+$"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, handlers.addtask_wait_text),
            ],
        },
        fallbacks=[CommandHandler("cancel", handlers.conv_cancel)],
        per_message=False,
    )

    newlink_conv = ConversationHandler(
        entry_points=[
            CommandHandler("newlink", handlers.newlink_start),
            CallbackQueryHandler(handlers.newlink_start, pattern=r"^admin:newlink$"),
        ],
        states={
            LINK_URL: [MessageHandler(filters.TEXT & ~filters.COMMAND, handlers.newlink_url)],
            LINK_LABEL: [
                CallbackQueryHandler(
                    handlers.newlink_label_suggested, pattern=r"^linklabel:suggested$"
                ),
                MessageHandler(filters.TEXT & ~filters.COMMAND, handlers.newlink_label_text),
            ],
        },
        fallbacks=[CommandHandler("cancel", handlers.conv_cancel)],
        per_message=False,
    )

    editlabel_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(handlers.editlabel_start, pattern=r"^editlabel:")],
        states={
            EDIT_LABEL_TEXT: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, handlers.editlabel_save)
            ]
        },
        fallbacks=[CommandHandler("cancel", handlers.conv_cancel)],
        per_message=False,
    )

    setnotice_conv = ConversationHandler(
        entry_points=[
            CommandHandler("setnotice", handlers.setnotice_start),
            CallbackQueryHandler(handlers.setnotice_start, pattern=r"^admin:notice$"),
        ],
        states={
            SET_NOTICE_TEXT: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, handlers.setnotice_save)
            ]
        },
        fallbacks=[CommandHandler("cancel", handlers.conv_cancel)],
        per_message=False,
    )

    textedit_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(handlers.textedit_start, pattern=r"^textedit:")],
        states={
            TEXT_INPUT: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, handlers.textedit_save)
            ]
        },
        fallbacks=[CommandHandler("cancel", handlers.conv_cancel)],
        per_message=False,
    )

    broadcast_conv = ConversationHandler(
        entry_points=[
            CommandHandler("broadcast", handlers.broadcast_start),
            CallbackQueryHandler(handlers.broadcast_start, pattern=r"^admin:broadcast$"),
        ],
        states={
            BROADCAST_MSG: [
                MessageHandler(~filters.COMMAND, handlers.broadcast_receive)
            ],
            BROADCAST_CONFIRM: [
                CallbackQueryHandler(
                    handlers.broadcast_confirm, pattern=r"^bcast:(confirm|cancel)$"
                )
            ],
        },
        fallbacks=[CommandHandler("cancel", handlers.conv_cancel)],
        per_message=False,
    )

    # Order matters: Conversations first, then commands, callbacks, and quick URL text handler.
    ptb_app.add_handler(addtask_conv)
    ptb_app.add_handler(newlink_conv)
    ptb_app.add_handler(editlabel_conv)
    ptb_app.add_handler(setnotice_conv)
    ptb_app.add_handler(textedit_conv)
    ptb_app.add_handler(broadcast_conv)

    ptb_app.add_handler(CommandHandler("start", handlers.cmd_start))
    ptb_app.add_handler(CommandHandler("help", handlers.cmd_help))
    ptb_app.add_handler(CommandHandler("admin", handlers.cmd_admin))
    ptb_app.add_handler(CommandHandler("tasks", handlers.cmd_tasks))
    ptb_app.add_handler(CommandHandler("links", handlers.cmd_links))
    ptb_app.add_handler(CommandHandler("texts", handlers.cmd_texts))

    ptb_app.add_handler(CallbackQueryHandler(handlers.cb_verify, pattern=r"^verify:"))
    ptb_app.add_handler(
        CallbackQueryHandler(
            handlers.cb_admin_actions,
            pattern=r"^(admin:(home|tasks|links|texts)|textview:|textreset:|toggletask:|deltask:|dellink:|preview:)",
        )
    )

    ptb_app.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, handlers.handle_quick_url)
    )
