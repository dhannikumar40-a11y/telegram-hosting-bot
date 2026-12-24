"""Entry point for the Telegram Cloud Hosting Bot (Bot API 10.3 Rich Messages Edition)."""

from __future__ import annotations

import asyncio
import logging
import sys

from telegram import BotCommand, BotCommandScopeChat, Update
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from config import Config
from database import Database
from handlers.admin import (
    admin_callback,
    admin_cmd,
    handle_admin_input,
    req_admin_callback,
    show_admin_home,
)
from handlers.bots import (
    bot_callback,
    handle_bot_text_input,
    handle_document_upload,
    mybots_cmd,
    show_my_bots,
    upload_cmd,
)
from handlers.common import (
    cancel_cmd,
    common_callback,
    handle_quick_request_text,
    handle_request_note_text,
    help_cmd,
    show_status,
    show_upload_guide,
    start_cmd,
    status_cmd,
    sync_and_check_access,
)
from process_manager import ProcessManager, summarize_last_error
from ui import (
    ADMIN_LABELS,
    DEPLOY_LABELS,
    MY_BOTS_LABELS,
    REPLY_NAV_LABELS,
    REQUEST_LABELS,
    STATUS_LABELS,
    build_bot_detail_card,
    build_my_bots_card,
    edit_rich,
    r_aside,
    r_btn,
    r_btn_rows,
    r_h,
    r_hr,
    sc_text,
    send_rich,
    set_panel_db,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger("hosting_bot")


async def _watchdog_loop(app: Application) -> None:
    config: Config = app.bot_data["config"]
    db: Database = app.bot_data["db"]
    pm: ProcessManager = app.bot_data["pm"]

    async def notify_user(user_id: int, rich_html: str, bot_id: str | None) -> None:
        # Live message-edit update: if user currently has that bot or My Bots open, update it in place!
        panel = db.get_user_panel(user_id)
        if panel and bot_id:
            if panel["view_name"] == "bot" and panel["view_ref"] == bot_id:
                bot = db.get_bot(bot_id)
                if bot:
                    metrics = pm.get_bot_metrics(bot)
                    card = build_bot_detail_card(
                        bot,
                        metrics=metrics,
                        notice=sc_text("🔄 Live update: bot status changed — check details below."),
                    )
                    edited = await edit_rich(app.bot, int(panel["chat_id"]), int(panel["message_id"]), card)
                    if edited is not None:
                        return
            elif panel["view_name"] == "mybots":
                user = db.get_user(user_id)
                if user:
                    bots = db.list_user_bots(user_id)
                    for idx, b in enumerate(bots):
                        if b["status"] == "running" and pm.is_bot_alive(b):
                            bots[idx] = {**b, "_mem_bytes": pm.get_bot_metrics(b)["memory_bytes"]}
                        elif b["status"] in {"crashed", "error"}:
                            bots[idx] = {**b, "_last_error": summarize_last_error(pm.read_log_tail(b, lines=25))}
                    slots_text = "∞" if (user_id in config.admin_ids or user.get("is_admin")) else f"{len(bots)}/{user['max_slots']}"
                    active_flt = panel.get("view_ref") or "all"
                    if active_flt not in {"all", "live", "crashed"}:
                        active_flt = "all"
                    edited = await edit_rich(
                        app.bot,
                        int(panel["chat_id"]),
                        int(panel["message_id"]),
                        build_my_bots_card(bots, slots_text=slots_text, flt=active_flt),
                    )
                    if edited is not None:
                        return

        if bot_id:
            rich_html += r_btn_rows([[r_btn("🤖 Open Bot", callback_data=f"bot:view:{bot_id}", style="primary")]])
        await send_rich(app.bot, user_id, rich_html)

    logger.info("Watchdog started (interval=%ss).", config.watchdog_interval_seconds)
    while True:
        try:
            await asyncio.sleep(config.watchdog_interval_seconds)
            await pm.watchdog_tick(notify=notify_user)
        except asyncio.CancelledError:
            logger.info("Watchdog stopped.")
            raise
        except Exception:
            logger.exception("Unexpected error in watchdog loop")


async def _post_init(app: Application) -> None:
    config: Config = app.bot_data["config"]
    pm: ProcessManager = app.bot_data["pm"]

    user_commands = [
        BotCommand("start", sc_text("Open dashboard & bottom menu")),
        BotCommand("mybots", sc_text("Manage hosted bots")),
        BotCommand("upload", sc_text("Upload a .py, .js, or .zip bot")),
        BotCommand("status", sc_text("Live server stats")),
        BotCommand("help", sc_text("Quick guide")),
        BotCommand("cancel", sc_text("Cancel current step")),
    ]
    admin_commands = user_commands + [
        BotCommand("admin", sc_text("Open admin control panel")),
    ]
    try:
        await app.bot.set_my_commands(user_commands)
        for admin_id in config.admin_ids:
            try:
                await app.bot.set_my_commands(admin_commands, scope=BotCommandScopeChat(chat_id=admin_id))
            except TelegramError:
                pass
    except TelegramError as exc:
        logger.warning("Failed to set bot commands: %s", exc)

    adopted, stale = await pm.reconcile_on_startup()
    logger.info("Startup reconciliation complete: adopted=%d, stale_reset=%d", adopted, stale)
    app.bot_data["watchdog_task"] = asyncio.create_task(_watchdog_loop(app))


async def _post_shutdown(app: Application) -> None:
    config: Config = app.bot_data["config"]
    pm: ProcessManager = app.bot_data["pm"]
    db: Database = app.bot_data["db"]

    task: asyncio.Task[None] | None = app.bot_data.get("watchdog_task")
    if task and not task.done():
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    if config.stop_bots_on_shutdown:
        logger.info("Stopping all hosted bots on shutdown...")
        await pm.stop_all_running()

    db.close()
    logger.info("Shutdown complete.")


async def _route_document(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await handle_admin_input(update, context):
        return
    await handle_document_upload(update, context)


async def _route_media(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await handle_admin_input(update, context)


async def _route_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    if not msg or not msg.text:
        return
    text = msg.text.strip()

    # Always let persistent Reply Keyboard buttons interrupt wizards & EDIT the active panel in place!
    if text in REPLY_NAV_LABELS:
        context.user_data.pop("awaiting", None)
        if text in DEPLOY_LABELS:
            await show_upload_guide(update, context, force_new=False)
        elif text in MY_BOTS_LABELS:
            user = await sync_and_check_access(update, context)
            if user:
                await show_my_bots(update, context, user, force_new=False)
        elif text in STATUS_LABELS:
            await show_status(update, context, force_new=False)
        elif text in ADMIN_LABELS:
            await admin_cmd(update, context)
        elif text in REQUEST_LABELS:
            await handle_quick_request_text(update, context)
        return

    if await handle_admin_input(update, context):
        return
    if await handle_bot_text_input(update, context):
        return
    if await handle_request_note_text(update, context):
        return


async def _error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.exception("Unhandled exception while processing update %r", update, exc_info=context.error)
    if isinstance(update, Update) and update.effective_chat:
        await send_rich(
            context.bot,
            int(update.effective_chat.id),
            r_h("⚠️ Something Went Wrong") + r_hr() + r_aside(sc_text("Please try that action again.")),
        )


def build_application(
    config: Config,
    *,
    db: Database | None = None,
    pm: ProcessManager | None = None,
) -> Application:
    database = db or Database(config.db_path)
    database.seed_defaults(
        config.admin_ids,
        default_slots=config.default_user_slots,
        force_join_channel=config.force_join_channel,
        force_join_invite_url=config.force_join_invite_url,
        max_upload_mb=config.max_upload_mb,
        max_bot_ram_mb=config.max_bot_ram_mb,
    )
    set_panel_db(database)
    manager = pm or ProcessManager(config, database)

    app = (
        ApplicationBuilder()
        .token(config.bot_token)
        .concurrent_updates(True)
        .post_init(_post_init)
        .post_shutdown(_post_shutdown)
        .build()
    )
    app.bot_data["config"] = config
    app.bot_data["db"] = database
    app.bot_data["pm"] = manager

    # Commands
    app.add_handler(CommandHandler(["start", "menu"], start_cmd))
    app.add_handler(CommandHandler("mybots", mybots_cmd))
    app.add_handler(CommandHandler("upload", upload_cmd))
    app.add_handler(CommandHandler("status", status_cmd))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("admin", admin_cmd))
    app.add_handler(CommandHandler("cancel", cancel_cmd))

    # Inline & Rich <tg-button-row> callbacks
    app.add_handler(
        CallbackQueryHandler(
            common_callback,
            pattern=r"^(nav:(home|upload|status|help|verify_join)|req:(quick|note|refresh))$",
        )
    )
    app.add_handler(CallbackQueryHandler(bot_callback, pattern=r"^(nav:mybots(:(all|live|crashed|refresh))?|bot:.+)$"))
    app.add_handler(CallbackQueryHandler(req_admin_callback, pattern=r"^reqadm:.+$"))
    app.add_handler(CallbackQueryHandler(admin_callback, pattern=r"^adm:.+$"))

    # File uploads, media, and Reply Keyboard / text wizards
    app.add_handler(MessageHandler(filters.Document.ALL, _route_document))
    app.add_handler(MessageHandler(filters.PHOTO | filters.VIDEO, _route_media))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, _route_text))

    app.add_error_handler(_error_handler)
    return app


def main() -> None:
    try:
        config = Config.from_env(require_token=True)
    except ValueError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        print("Copy .env.example to .env and configure BOT_TOKEN and ADMIN_IDS.", file=sys.stderr)
        sys.exit(1)

    logger.info("Starting Telegram Hosting Bot (admins=%s, data=%s)...", sorted(config.admin_ids), config.data_dir)
    app = build_application(config)
    app.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=True)


if __name__ == "__main__":
    main()
