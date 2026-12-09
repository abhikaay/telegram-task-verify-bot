from __future__ import annotations

import os
import tempfile
import unittest
from datetime import timedelta

from bot.config import Config
from bot.models import (
    LockedLink,
    TaskItem,
    infer_label_from_url,
    normalize_url,
    parse_channel_input,
    parse_label_and_url,
    utcnow,
)
from bot.storage import SQLiteStorage
from bot.verifier import evaluate_channel_task, evaluate_link_task


class TestModelsAndParsing(unittest.TestCase):
    def test_normalize_url(self) -> None:
        self.assertEqual(normalize_url("youtube.com"), "https://youtube.com")
        self.assertEqual(
            normalize_url("https://youtu.be/dQw4w9WgXcQ"),
            "https://youtu.be/dQw4w9WgXcQ",
        )
        self.assertEqual(
            normalize_url("t.me/MyOtherBot?start=123"),
            "https://t.me/MyOtherBot?start=123",
        )
        self.assertIsNone(normalize_url("hello world"))
        self.assertIsNone(normalize_url("justtext"))

    def test_infer_and_parse_label_and_url(self) -> None:
        self.assertEqual(infer_label_from_url("https://youtube.com/watch?v=1"), "Here YouTube")
        self.assertEqual(
            parse_label_and_url("youtube.com"),
            ("Here YouTube", "https://youtube.com"),
        )
        self.assertEqual(
            parse_label_and_url("Here YouTube | youtube.com"),
            ("Here YouTube", "https://youtube.com"),
        )
        self.assertEqual(
            parse_label_and_url("My Secret Video - https://youtu.be/abc"),
            ("My Secret Video", "https://youtu.be/abc"),
        )
        self.assertIsNone(parse_label_and_url("not a link"))

    def test_parse_channel_input(self) -> None:
        self.assertEqual(
            parse_channel_input("@my_channel"),
            ("@my_channel", "https://t.me/my_channel"),
        )
        self.assertEqual(
            parse_channel_input("https://t.me/my_channel"),
            ("@my_channel", "https://t.me/my_channel"),
        )
        self.assertEqual(parse_channel_input("-1001234567890"), ("-1001234567890", None))


class TestConfig(unittest.TestCase):
    def test_render_external_url_detection(self) -> None:
        old_env = os.environ.copy()
        try:
            os.environ["BOT_TOKEN"] = "123:abc"
            os.environ["ADMIN_IDS"] = "111, 222"
            os.environ["RENDER_EXTERNAL_URL"] = "https://my-bot.onrender.com/"
            os.environ["MONGODB_URI"] = (
                "mongodb+srv://user:pass@cluster0.example.mongodb.net/?retryWrites=true&w=majority&=Cluster0"
            )
            os.environ.pop("WEBHOOK_BASE_URL", None)
            os.environ["FORCE_POLLING"] = "false"

            cfg = Config.from_env()
            self.assertEqual(cfg.webhook_base_url, "https://my-bot.onrender.com")
            self.assertTrue(cfg.use_webhook)
            self.assertEqual(cfg.webhook_url, "https://my-bot.onrender.com/webhook")
            self.assertEqual(
                cfg.mongodb_uri,
                "mongodb+srv://user:pass@cluster0.example.mongodb.net/?retryWrites=true&w=majority",
            )
            self.assertTrue(cfg.is_admin(111))
            self.assertTrue(cfg.is_admin(222))
            self.assertFalse(cfg.is_admin(999))
        finally:
            os.environ.clear()
            os.environ.update(old_env)


class TestVerificationAndSQLiteStorage(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp_dir.name, "test.db")
        self.storage = SQLiteStorage(self.db_path)
        await self.storage.init()

    async def asyncTearDown(self) -> None:
        await self.storage.close()
        self.tmp_dir.cleanup()

    async def test_task_link_and_click_verification_flow(self) -> None:
        task = await self.storage.add_task(
            TaskItem(
                task_id="t1",
                task_type="link",
                title="Start Helper Bot",
                url="https://t.me/HelperBot?start=1",
                instruction="Open bot and press Start",
                wait_seconds=5,
            )
        )
        link = await self.storage.create_link(
            LockedLink(
                slug="yt123",
                label="Here YouTube",
                destination_url="https://youtube.com",
                created_by=111,
            )
        )
        self.assertEqual(link.label, "Here YouTube")

        # User opens /start yt123 -> click record created, not clicked yet
        rec = await self.storage.get_or_create_click(
            user_id=555, slug="yt123", task_id=task.task_id, target_url=task.url
        )
        res_unclicked = evaluate_link_task(
            task, rec, require_redirect_click=True, now=utcnow()
        )
        self.assertFalse(res_unclicked.passed)

        # User clicks /go/{token}
        hit = await self.storage.record_click_hit(rec.token)
        self.assertIsNotNone(hit)
        assert hit is not None
        self.assertIsNotNone(hit.clicked_at)

        # Too early (2 seconds after click, requires 5s)
        too_early = (hit.clicked_at or utcnow()) + timedelta(seconds=2)
        res_early = evaluate_link_task(
            task, hit, require_redirect_click=True, now=too_early
        )
        self.assertFalse(res_early.passed)
        self.assertIn("3s", res_early.reason)

        # After 6 seconds -> passes!
        after_wait = (hit.clicked_at or utcnow()) + timedelta(seconds=6)
        res_ok = evaluate_link_task(
            task, hit, require_redirect_click=True, now=after_wait
        )
        self.assertTrue(res_ok.passed)

        await self.storage.increment_unlock_count("yt123")
        updated_link = await self.storage.get_link("yt123")
        assert updated_link is not None
        self.assertEqual(updated_link.unlock_count, 1)

    async def test_channel_verification_eval(self) -> None:
        ch_task = TaskItem(
            task_id="c1",
            task_type="channel",
            title="Join Main Channel",
            url="https://t.me/MainChannel",
            instruction="Join our channel",
            chat_id="@MainChannel",
        )
        self.assertFalse(evaluate_channel_task(ch_task, "left").passed)
        self.assertFalse(evaluate_channel_task(ch_task, "kicked").passed)
        self.assertTrue(evaluate_channel_task(ch_task, "member").passed)
        self.assertTrue(evaluate_channel_task(ch_task, "administrator").passed)
        self.assertTrue(
            evaluate_channel_task(ch_task, "restricted", is_restricted_member=True).passed
        )

    async def test_user_tracking_and_text_customization(self) -> None:
        from bot.texts import TEXT_DEF_MAP, render_template

        await self.storage.upsert_user(101, "alice", "Alice")
        await self.storage.upsert_user(102, None, "Bob")
        await self.storage.mark_user_blocked(102, True)

        active_ids = await self.storage.list_active_user_ids()
        self.assertEqual(active_ids, [101])
        stats = await self.storage.get_stats()
        self.assertEqual(stats["users_total"], 2)
        self.assertEqual(stats["users_active"], 1)

        # Returning user clears blocked flag
        await self.storage.upsert_user(102, "bob_new", "Bob")
        self.assertEqual(await self.storage.list_active_user_ids(), [101, 102])

        # Text customization & reset
        await self.storage.set_setting("welcome_text", "Hi {name} {unknown}!")
        custom_welcome = await self.storage.get_setting("welcome_text", "")
        rendered = render_template(
            custom_welcome, escape_html_values=True, name="A & B"
        )
        self.assertEqual(rendered, "Hi A &amp; B {unknown}!")

        deleted = await self.storage.delete_setting("welcome_text")
        self.assertTrue(deleted)
        self.assertEqual(
            await self.storage.get_setting(
                "welcome_text", TEXT_DEF_MAP["welcome_text"].default
            ),
            TEXT_DEF_MAP["welcome_text"].default,
        )

        # Custom error messages in verifier
        task = TaskItem(
            task_id="t_custom",
            task_type="link",
            title="Sponsor",
            url="https://example.com",
            instruction="Visit",
            wait_seconds=10,
        )
        res = evaluate_link_task(
            task,
            None,
            require_redirect_click=True,
            not_opened_text="Pehle link kholo!",
        )
        self.assertEqual(res.reason, "Pehle link kholo!")


if __name__ == "__main__":
    unittest.main()
