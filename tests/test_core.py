"""Unit and integration tests for the Telegram Hosting Bot."""

from __future__ import annotations

import asyncio
import os
import shutil
import tempfile
import unittest
import zipfile
from pathlib import Path

from bot import build_application
from config import Config
from database import Database
from process_manager import (
    ArchiveError,
    ProcessManager,
    detect_runtime_and_entrypoint,
    extract_zip_safely,
    parse_env_text,
)
from ui import (
    BTN_ADMIN,
    BTN_DEPLOY,
    BTN_MY_BOTS,
    BTN_STATUS,
    build_access_gate_card,
    build_admin_home_card,
    build_admin_request_card,
    build_admin_user_card,
    build_bot_config_card,
    build_bot_detail_card,
    build_confirm_delete_card,
    build_env_card,
    build_force_join_card,
    build_help_card,
    build_logs_card,
    build_my_bots_card,
    build_server_status_card,
    build_upload_guide_card,
    build_welcome_card,
    extract_fallback_markup,
    gate_reply_kb,
    main_reply_kb,
    progress_bar,
    rich_to_fallback_html,
    sc,
    sc_text,
)


def _make_config(tmp_root: Path) -> Config:
    data_dir = tmp_root / "data"
    bots_dir = data_dir / "bots"
    tmp_dir = data_dir / "tmp"
    for d in (data_dir, bots_dir, tmp_dir):
        d.mkdir(parents=True, exist_ok=True)
    return Config(
        bot_token="123456:TEST_HOST_SECRET_TOKEN",
        admin_ids=frozenset({999001}),
        base_dir=tmp_root,
        data_dir=data_dir.resolve(),
        bots_dir=bots_dir.resolve(),
        tmp_dir=tmp_dir.resolve(),
        db_path=(data_dir / "test.db").resolve(),
        force_join_channel="",
        force_join_invite_url="",
        default_user_slots=2,
        max_upload_mb=20,
        max_extract_mb=50,
        max_archive_files=200,
        max_bot_ram_mb=512,
        install_timeout_seconds=60,
        auto_restart_max_retries=2,
        watchdog_interval_seconds=10,
        log_max_bytes=1024 * 1024,
        stop_bots_on_shutdown=True,
        support_contact="@support",
        python_executable=shutil.which("python3") or "python3",
        node_executable=shutil.which("node"),
        npm_executable=shutil.which("npm"),
    )


class TestDatabaseAndApproval(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="hb_db_"))
        self.db = Database(self.tmp / "hosting.db")
        self.db.seed_defaults(
            frozenset({999001}),
            default_slots=2,
            force_join_channel="",
            force_join_invite_url="",
            max_upload_mb=20,
            max_bot_ram_mb=512,
        )

    def tearDown(self) -> None:
        self.db.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_access_request_atomic_approval(self) -> None:
        user = self.db.upsert_user(1001, username="rahul", first_name="Rahul")
        self.assertEqual(user["status"], "new")

        req = self.db.create_access_request(1001, reason="Want to host my Python quiz bot")
        self.assertEqual(req["status"], "pending")
        self.assertEqual(self.db.count_pending_requests(), 1)
        self.assertEqual(self.db.get_user(1001)["status"], "pending")

        self.db.save_request_admin_messages(req["id"], [{"chat_id": 999001, "message_id": 42}])
        fetched = self.db.get_access_request(req["id"])
        self.assertEqual(fetched["admin_messages"], [{"chat_id": 999001, "message_id": 42}])

        # First admin approves with 5 slots.
        resolved = self.db.resolve_access_request(req["id"], "approved", reviewed_by=999001, slots=5)
        self.assertIsNotNone(resolved)
        self.assertEqual(resolved["status"], "approved")
        self.assertEqual(self.db.get_user(1001)["max_slots"], 5)
        self.assertEqual(self.db.get_user(1001)["status"], "approved")

        # Second concurrent admin cannot double-process the same request.
        duplicate = self.db.resolve_access_request(req["id"], "rejected", reviewed_by=999002)
        self.assertIsNone(duplicate)

    def test_env_vars_crud(self) -> None:
        self.db.upsert_user(1002, first_name="Priya")
        bot = self.db.create_bot(
            bot_id="abcd1234",
            user_id=1002,
            name="demo",
            runtime="python",
            entrypoint="bot.py",
            work_dir=str(self.tmp / "demo"),
        )
        self.db.set_bot_env_bulk(bot["id"], {"API_KEY": "secret123", "DEBUG": "true"})
        self.assertEqual(self.db.get_bot_env(bot["id"]), {"API_KEY": "secret123", "DEBUG": "true"})
        self.assertTrue(self.db.delete_bot_env_var(bot["id"], "DEBUG"))
        self.assertEqual(self.db.get_bot_env(bot["id"]), {"API_KEY": "secret123"})
        self.assertEqual(self.db.clear_bot_env(bot["id"]), 1)
        self.assertEqual(self.db.get_bot_env(bot["id"]), {})

    def test_user_panel_tracking(self) -> None:
        self.db.set_user_panel(8136, 8136, 101, view_name="home")
        p = self.db.get_user_panel(8136)
        self.assertIsNotNone(p)
        self.assertEqual((p["chat_id"], p["message_id"], p["view_name"]), (8136, 101, "home"))

        self.db.set_user_panel(8136, 8136, 101, view_name="bot", view_ref="67caf712")
        p2 = self.db.get_user_panel(8136)
        self.assertEqual((p2["view_name"], p2["view_ref"]), ("bot", "67caf712"))

        self.db.clear_user_panel(8136)
        self.assertIsNone(self.db.get_user_panel(8136))


class TestArchiveAndUI(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="hb_zip_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_zip_slip_blocked(self) -> None:
        zpath = self.tmp / "evil.zip"
        with zipfile.ZipFile(zpath, "w") as zf:
            zf.writestr("../../outside.py", "print('pwn')")
        with self.assertRaises(ArchiveError):
            extract_zip_safely(zpath, self.tmp / "dest")

    def test_single_wrapper_flattened_and_entrypoint_detected(self) -> None:
        zpath = self.tmp / "proj.zip"
        with zipfile.ZipFile(zpath, "w") as zf:
            zf.writestr("my-bot-main/bot.py", "print('hello')")
            zf.writestr("my-bot-main/requirements.txt", "")
        dest = self.tmp / "app"
        count = extract_zip_safely(zpath, dest)
        self.assertEqual(count, 2)
        self.assertTrue((dest / "bot.py").is_file())
        runtime, entry = detect_runtime_and_entrypoint(dest)
        self.assertEqual((runtime, entry), ("python", "bot.py"))

    def test_node_package_json_entrypoint(self) -> None:
        app = self.tmp / "nodeapp"
        app.mkdir()
        (app / "package.json").write_text('{"main": "src/start.js"}', encoding="utf-8")
        (app / "src").mkdir()
        (app / "src" / "start.js").write_text("console.log('hi')", encoding="utf-8")
        runtime, entry = detect_runtime_and_entrypoint(app)
        self.assertEqual((runtime, entry), ("node", "src/start.js"))

    def test_parse_env_text(self) -> None:
        pairs, errs = parse_env_text(
            "# comment\nexport TOKEN='abc123'\nMODE=prod\nBADLINE\n123BAD=val\n"
        )
        self.assertEqual(pairs, {"TOKEN": "abc123", "MODE": "prod"})
        self.assertEqual(len(errs), 2)

    def test_rich_ui_escaping_tables_and_reply_keyboards(self) -> None:
        user = {"user_id": 123, "first_name": "<b>Hack</b>", "username": "x&y", "status": "pending", "max_slots": 2}
        bot = {"id": "a1b2c3d4", "user_id": 123, "name": "<img src=x>", "runtime": "python", "entrypoint": "bot.py", "status": "running", "auto_restart": 1, "_mem_bytes": 1024 * 1024}
        sys_stats = {"cpu_percent": 20, "ram_used": 100, "ram_total": 1000, "ram_percent": 10, "disk_used": 10, "disk_total": 100, "disk_percent": 10, "uptime_seconds": 65, "python_version": "3.12", "node_version": "22"}
        db_stats = {"users_total": 5, "users_approved": 3, "users_pending": 2, "users_rejected": 0, "users_banned": 0, "pending_requests": 2, "bots_total": 4, "bots_running": 2, "bots_stopped": 1, "bots_crashed": 1}

        cards = [
            build_welcome_card(user, [bot], max_upload_mb=20, is_admin=True, pending_count=3),
            build_access_gate_card(user),
            build_admin_request_card({"id": 7, "user_id": 123, "first_name": "A", "status": "pending", "reason": "<test>", "created_at": "now"}),
            build_force_join_card("@demo", "https://t.me/demo"),
            build_upload_guide_card(20),
            build_my_bots_card([bot], slots_text="1/2"),
            build_bot_detail_card(bot, metrics={"alive": True, "cpu_percent": 1.2, "memory_bytes": 10240, "process_count": 1}, env_count=2),
            build_bot_config_card(bot),
            build_logs_card(bot, "<script>alert(1)</script>", 60),
            build_env_card(bot, {"SECRET_KEY": "supersecretvalue"}, reveal=False),
            build_env_card(bot, {"SECRET_KEY": "supersecretvalue"}, reveal=True),
            build_server_status_card(sys_stats, db_stats),
            build_help_card(),
            build_admin_home_card(db_stats, sys_stats, fj="@ch", auto_app=False, maint=False),
            build_admin_user_card(user, 1, 1),
            build_confirm_delete_card(bot),
        ]

        # Escaping checks
        self.assertNotIn("<script>", cards[8])
        self.assertIn("&lt;script&gt;", cards[8])
        self.assertNotIn("<b>Hack</b>", cards[1])
        self.assertIn("&lt;b&gt;Hack&lt;/b&gt;", cards[0])
        self.assertIn("••••", cards[9])
        self.assertIn("supersecretvalue", cards[10])
        self.assertIn("50%", progress_bar(50))

        # Requested minimal button checks:
        # 1) Access Request card has ONLY Approve and Reject buttons (in small caps)
        req_kb = extract_fallback_markup(cards[2])
        req_labels = [btn.text for row in req_kb.inline_keyboard for btn in row]
        self.assertEqual(req_labels, ["✅ ᴀᴘᴘʀᴏᴠᴇ", "❌ ʀᴇᴊᴇᴄᴛ"])

        # 2) My Bots list does NOT show Stop or Start buttons, keeps dynamic bot name exact, has filters + Refresh
        mybots_kb = extract_fallback_markup(cards[5])
        mybots_labels = [btn.text for row in mybots_kb.inline_keyboard for btn in row]
        self.assertFalse(any("sᴛᴏᴘ" in lbl or "sᴛᴀʀᴛ" in lbl or "Stop" in lbl or "Start" in lbl for lbl in mybots_labels))
        self.assertIn("🟢 <img src=x>", mybots_labels)
        self.assertIn("🔄 ʀᴇꜰʀᴇsʜ", mybots_labels)
        self.assertIn("ᴀʟʟ (1)", mybots_labels)
        self.assertIn("🟢 ʟɪᴠᴇ (1)", mybots_labels)
        self.assertIn("💥 ᴄʀᴀsʜᴇᴅ (0)", mybots_labels)
        crashed_empty = build_my_bots_card([bot], slots_text="1/2", flt="crashed")
        self.assertIn("ɴᴏ ᴄʀᴀsʜᴇᴅ ʙᴏᴛs", crashed_empty)
        self.assertNotIn("<img src=x>", crashed_empty)

        # 3) Bot Detail Panel does NOT show Env button, has Refresh button, and keeps dynamic bot name exact
        detail_kb = extract_fallback_markup(cards[6])
        detail_labels = [btn.text for row in detail_kb.inline_keyboard for btn in row]
        self.assertFalse(any("ᴇɴᴠ" in lbl or "Env" in lbl for lbl in detail_labels))
        self.assertIn("🔄 ʀᴇꜰʀᴇsʜ", detail_labels)
        self.assertIn("<h3>🤖 &lt;img src=x&gt;</h3>", cards[6])

        # 3b) Config panel includes Rename button & Welcome/Admin use D K HOSTING branding
        cfg_kb = extract_fallback_markup(cards[7])
        cfg_labels = [btn.text for row in cfg_kb.inline_keyboard for btn in row]
        self.assertIn("✏️ ʀᴇɴᴀᴍᴇ", cfg_labels)
        self.assertIn("ᴅ ᴋ ʜᴏsᴛɪɴɢ", cards[0])
        self.assertIn("ᴅ ᴋ ʜᴏsᴛɪɴɢ", cards[13])
        self.assertIn("IST", cards[0])

        # 4) Small caps helper preserves HTML tags, entities, /commands, @mentions, URLs, and extensions
        self.assertEqual(sc("My Bot"), "ᴍʏ ʙᴏᴛ")
        preserved = sc_text("Send <code>bot.py</code> to @DKHOSTING_BOT via /upload https://t.me/test &amp; enjoy")
        self.assertIn("<code>", preserved)
        self.assertIn(".py</code>", preserved)
        self.assertIn("@DKHOSTING_BOT", preserved)
        self.assertIn("/upload", preserved)
        self.assertIn("https://t.me/test", preserved)
        self.assertIn("&amp;", preserved)
        self.assertIn("sᴇɴᴅ", preserved)

        # Native table + button extraction checks
        for card in cards:
            self.assertNotIn("━━━", card)
            if "<tg-button-row" in card:
                kb = extract_fallback_markup(card)
                self.assertIsNotNone(kb)
                for row in kb.inline_keyboard:
                    for btn in row:
                        if btn.callback_data:
                            self.assertLessEqual(len(btn.callback_data.encode("utf-8")), 64)
            fb_text = rich_to_fallback_html(card)
            self.assertNotIn("<tg-button-row", fb_text)
            self.assertNotIn("<table", fb_text)

        # Styled ReplyKeyboardMarkup checks (2 -> 1 -> 1 layout, small caps)
        rk_admin = main_reply_kb(is_admin=True, pending_count=2)
        self.assertEqual([btn.text for btn in rk_admin.keyboard[0]], [BTN_DEPLOY, BTN_STATUS])
        self.assertEqual([btn.text for btn in rk_admin.keyboard[1]], [BTN_MY_BOTS])
        self.assertEqual(rk_admin.keyboard[1][0].style, "success")
        self.assertEqual([btn.text for btn in rk_admin.keyboard[2]], [BTN_ADMIN])
        self.assertEqual(rk_admin.keyboard[2][0].style, "danger")
        self.assertTrue(rk_admin.is_persistent)

        rk_user = main_reply_kb(is_admin=False)
        self.assertEqual(len(rk_user.keyboard), 2)
        self.assertEqual([btn.text for btn in rk_user.keyboard[0]], [BTN_DEPLOY, BTN_STATUS])
        self.assertEqual([btn.text for btn in rk_user.keyboard[1]], [BTN_MY_BOTS])
        self.assertNotIn(BTN_ADMIN, [btn.text for row in rk_user.keyboard for btn in row])
        self.assertIsNotNone(gate_reply_kb("new"))

    def test_auto_dependency_detection_and_error_summary(self) -> None:
        from process_manager import detect_node_packages, detect_python_packages, summarize_last_error

        py_app = self.tmp / "py_single"
        py_app.mkdir()
        (py_app / "helper.py").write_text("X = 1\n", encoding="utf-8")
        (py_app / "otp_bot.py").write_text(
            "import os, json, requests, telebot\nfrom bs4 import BeautifulSoup\nimport helper\n",
            encoding="utf-8",
        )
        pkgs = detect_python_packages(py_app)
        self.assertEqual(pkgs, ["requests", "pyTelegramBotAPI", "beautifulsoup4"])

        js_app = self.tmp / "js_single"
        js_app.mkdir()
        (js_app / "index.js").write_text(
            "const fs = require('fs');\nconst axios = require('axios');\nconst local = require('./u');\nimport { Bot } from 'grammy';\n",
            encoding="utf-8",
        )
        self.assertEqual(detect_node_packages(js_app), ["axios", "grammy"])

        err = summarize_last_error("Traceback...\nModuleNotFoundError: No module named 'requests'\n")
        self.assertIn("requests", err)
        crashed_card = build_my_bots_card(
            [{"id": "abcd1234", "name": "otp_bot", "runtime": "python", "entrypoint": "otp_bot.py", "status": "crashed", "_last_error": err}],
            slots_text="∞",
        )
        self.assertIn("requests", crashed_card)
        self.assertIn("otp_bot", crashed_card)


class TestProcessManagerLifecycle(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="hb_pm_"))
        self.config = _make_config(self.tmp)
        self.db = Database(self.config.db_path)
        self.db.seed_defaults(
            self.config.admin_ids,
            default_slots=2,
            force_join_channel="",
            force_join_invite_url="",
            max_upload_mb=20,
            max_bot_ram_mb=512,
        )
        self.db.upsert_user(555, first_name="Tester")
        self.pm = ProcessManager(self.config, self.db)

    async def asyncTearDown(self) -> None:
        await self.pm.stop_all_running()
        self.db.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    async def test_python_lifecycle_env_sanitization_and_watchdog(self) -> None:
        # Simulate a sensitive host env variable that must NEVER leak into hosted child scripts.
        os.environ["BOT_TOKEN"] = "SUPER_SECRET_HOST_TOKEN"
        try:
            script = self.tmp / "hello_bot.py"
            script.write_text(
                "import os, time\n"
                "print('HOST_LEAK=' + str('BOT_TOKEN' in os.environ))\n"
                "print('CUSTOM_ENV=' + os.environ.get('MY_APP_KEY', 'MISSING'))\n"
                "while True:\n"
                "    time.sleep(0.5)\n",
                encoding="utf-8",
            )
            bot, notices = await self.pm.prepare_new_bot(
                user_id=555, uploaded_path=script, original_filename="hello_bot.py"
            )
            self.assertTrue(notices)
            self.db.set_bot_env_var(bot["id"], "MY_APP_KEY", "value_from_env")

            ok, msg = await self.pm.start_bot(bot["id"])
            self.assertTrue(ok, msg)
            bot = self.db.get_bot(bot["id"])
            self.assertTrue(self.pm.is_bot_alive(bot))

            await asyncio.sleep(0.3)
            logs = self.pm.read_log_tail(bot, lines=50)
            self.assertIn("HOST_LEAK=False", logs)
            self.assertIn("CUSTOM_ENV=value_from_env", logs)

            metrics = self.pm.get_bot_metrics(bot)
            self.assertTrue(metrics["alive"])
            self.assertGreater(metrics["memory_bytes"], 0)

            # Kill process externally to simulate unexpected crash, then verify watchdog auto-restarts!
            import signal

            os.kill(bot["pid"], signal.SIGKILL)
            await asyncio.sleep(0.3)
            notifications: list[tuple[int, str, str | None]] = []

            async def capture_notify(uid: int, text: str, bid: str | None) -> None:
                notifications.append((uid, text, bid))

            await self.pm.watchdog_tick(notify=capture_notify)
            bot_after = self.db.get_bot(bot["id"])
            self.assertTrue(self.pm.is_bot_alive(bot_after))
            self.assertTrue(any("ᴀᴜᴛᴏ-ʀᴇsᴛᴀʀᴛᴇᴅ" in n[1] for n in notifications))

            # Update files while preserving env vars.
            script_v2 = self.tmp / "hello_v2.py"
            script_v2.write_text(
                "import os, time\nprint('V2_OK=' + os.environ.get('MY_APP_KEY', ''))\nwhile True: time.sleep(0.5)\n",
                encoding="utf-8",
            )
            await self.pm.update_bot_files(bot["id"], uploaded_path=script_v2, original_filename="hello_v2.py")
            ok_v2, msg_v2 = await self.pm.start_bot(bot["id"])
            self.assertTrue(ok_v2, msg_v2)
            await asyncio.sleep(0.3)
            self.assertIn("V2_OK=value_from_env", self.pm.read_log_tail(bot_after, lines=50))

            # Delete cleans up process + directory.
            work_dir = Path(bot_after["work_dir"])
            self.assertTrue(work_dir.exists())
            ok_del, _ = await self.pm.delete_bot(bot["id"])
            self.assertTrue(ok_del)
            self.assertFalse(work_dir.exists())
            self.assertIsNone(self.db.get_bot(bot["id"]))
        finally:
            os.environ.pop("BOT_TOKEN", None)

    async def test_node_bot_lifecycle(self) -> None:
        if not self.config.node_executable:
            self.skipTest("Node.js not installed")
        js = self.tmp / "index.js"
        js.write_text(
            "console.log('NODE_STARTED=' + (process.env.GREETING || 'none'));\n"
            "setInterval(() => {}, 1000);\n",
            encoding="utf-8",
        )
        bot, _ = await self.pm.prepare_new_bot(user_id=555, uploaded_path=js, original_filename="index.js")
        self.assertEqual(bot["runtime"], "node")
        self.db.set_bot_env_var(bot["id"], "GREETING", "namaste")
        ok, msg = await self.pm.start_bot(bot["id"])
        self.assertTrue(ok, msg)
        await asyncio.sleep(0.3)
        self.assertIn("NODE_STARTED=namaste", self.pm.read_log_tail(bot, lines=20))
        ok_stop, _ = await self.pm.stop_bot(bot["id"])
        self.assertTrue(ok_stop)
        self.assertFalse(self.pm.is_bot_alive(self.db.get_bot(bot["id"])))

    def test_application_builds_cleanly(self) -> None:
        app = build_application(self.config, db=self.db, pm=self.pm)
        self.assertGreaterEqual(len(app.handlers[0]), 12)

    async def test_send_or_edit_rich_posts_fresh_at_bottom_for_reply_kb(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch

        import ui

        ui.set_panel_db(self.db)
        self.db.set_user_panel(555, 555, 100, view_name="home")
        fake_bot = SimpleNamespace()
        sent_msg = SimpleNamespace(chat_id=555, message_id=205)
        fake_update = SimpleNamespace(
            get_bot=lambda: fake_bot,
            callback_query=None,
            effective_user=SimpleNamespace(id=555),
            effective_chat=SimpleNamespace(id=555),
            message=SimpleNamespace(message_id=204),
        )
        with (
            patch.object(ui, "send_rich", new=AsyncMock(return_value=sent_msg)) as mock_send,
            patch.object(ui, "edit_rich", new=AsyncMock(return_value=True)) as mock_edit,
            patch.object(ui, "delete_msg_quietly", new=AsyncMock()) as mock_del,
        ):
            await ui.send_or_edit_rich(fake_update, "<h3>Hi</h3>", view_name="mybots", view_ref="all", cleanup_trigger=True)
            mock_edit.assert_not_awaited()
            mock_send.assert_awaited_once()
            # Trigger message (204) and old panel (100) deleted; new panel (205) saved
            self.assertEqual([c.args[2] for c in mock_del.await_args_list], [204, 100])
            self.assertEqual(self.db.get_user_panel(555)["message_id"], 205)

            # Inline callback edits its own message in place
            cb_update = SimpleNamespace(
                get_bot=lambda: fake_bot,
                callback_query=SimpleNamespace(message=SimpleNamespace(chat_id=555, message_id=205)),
                effective_user=SimpleNamespace(id=555),
                effective_chat=SimpleNamespace(id=555),
                message=None,
            )
            mock_send.reset_mock()
            await ui.send_or_edit_rich(cb_update, "<h3>Updated</h3>", view_name="mybots", view_ref="live")
            mock_edit.assert_awaited_once()
            mock_send.assert_not_awaited()
            self.assertEqual(self.db.get_user_panel(555)["view_ref"], "live")


if __name__ == "__main__":
    unittest.main()
