"""Common guards (authorized request approval, ban, force-join, maintenance), Rich navigation, and commands."""

from __future__ import annotations

import logging
from typing import Any

from telegram import Update
from telegram.constants import ChatMemberStatus
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from config import Config
from database import Database
from process_manager import ProcessManager
from ui import (
    back_row,
    build_access_gate_card,
    build_admin_request_card,
    build_force_join_card,
    build_help_card,
    build_server_status_card,
    build_upload_guide_card,
    build_welcome_card,
    esc,
    gate_reply_kb,
    main_reply_kb,
    r_aside,
    r_btn,
    r_btn_rows,
    r_h,
    r_hr,
    r_table,
    sc,
    sc_text,
    send_or_edit_rich,
    send_rich,
)

logger = logging.getLogger(__name__)


def get_deps(context: ContextTypes.DEFAULT_TYPE) -> tuple[Config, Database, ProcessManager]:
    return (
        context.application.bot_data["config"],
        context.application.bot_data["db"],
        context.application.bot_data["pm"],
    )


def is_admin(user_id: int, config: Config, db: Database) -> bool:
    if user_id in config.admin_ids:
        return True
    row = db.get_user(user_id)
    return bool(row and row.get("is_admin"))


def resolve_invite_url(channel: str, custom_url: str) -> str | None:
    if custom_url:
        return custom_url
    if channel.startswith("@") and len(channel) > 1:
        return f"https://t.me/{channel[1:]}"
    if channel.startswith(("https://t.me/", "http://t.me/")):
        return channel
    return None


async def check_force_join(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    user_id: int,
) -> bool:
    """Return True if the user satisfies the configured force-join channel requirement."""
    config, db, _ = get_deps(context)
    if is_admin(user_id, config, db):
        return True

    channel = db.get_setting("force_join_channel", "").strip()
    if not channel:
        return True

    invite_url = resolve_invite_url(channel, db.get_setting("force_join_invite_url", "").strip())
    chat_ref: str | int = int(channel) if channel.lstrip("-").isdigit() else channel

    try:
        member = await context.bot.get_chat_member(chat_id=chat_ref, user_id=user_id)
        if member.status in {
            ChatMemberStatus.MEMBER,
            ChatMemberStatus.ADMINISTRATOR,
            ChatMemberStatus.OWNER,
            ChatMemberStatus.RESTRICTED,
        }:
            return True
    except TelegramError as exc:
        logger.warning("Force-join check failed for channel %s (user %s): %s", channel, user_id, exc)
        row = [r_btn("📢 Join Channel", url=invite_url, style="primary")] if invite_url else []
        row.append(r_btn("🔄 Retry", callback_data="nav:verify_join", style="success"))
        html_text = (
            r_h("⚠️ Verification Unavailable")
            + r_hr()
            + r_aside(sc_text("Could not check channel membership right now. Ensure the bot is an admin in the channel or contact an admin."))
            + r_btn_rows([row])
        )
        await send_or_edit_rich(update, html_text)
        return False

    await send_or_edit_rich(update, build_force_join_card(channel, invite_url))
    return False


async def sync_and_check_access(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    require_force_join: bool = True,
) -> dict[str, Any] | None:
    """Upsert user profile, enforce ban/maintenance/approval/force-join gates, return user dict or None."""
    tg_user = update.effective_user
    if tg_user is None:
        return None
    config, db, _ = get_deps(context)
    admin_flag = tg_user.id in config.admin_ids
    user = db.upsert_user(
        tg_user.id,
        username=tg_user.username or "",
        first_name=tg_user.first_name or "",
        last_name=tg_user.last_name or "",
        is_admin=admin_flag,
    )

    is_cb = update.callback_query is not None

    if user["status"] == "banned" and not admin_flag:
        await send_or_edit_rich(
            update,
            build_access_gate_card(user, support_contact=config.support_contact),
            reply_markup=None if is_cb else gate_reply_kb("banned"),
        )
        return None

    if db.get_bool_setting("maintenance_mode", False) and not is_admin(tg_user.id, config, db):
        html_text = (
            r_h("🛠 Maintenance Mode")
            + r_hr()
            + r_aside(sc_text("The hosting service is briefly under maintenance. Running bots stay monitored — please try again soon."))
        )
        await send_or_edit_rich(update, html_text)
        return None

    if user["status"] != "approved" and not is_admin(tg_user.id, config, db):
        latest = db.get_latest_request_for_user(tg_user.id)
        await send_or_edit_rich(
            update,
            build_access_gate_card(user, latest_request=latest, support_contact=config.support_contact),
            reply_markup=None if is_cb else gate_reply_kb(user["status"]),
        )
        return None

    if require_force_join and not await check_force_join(update, context, tg_user.id):
        return None

    return user


async def show_main_menu(update: Update, context: ContextTypes.DEFAULT_TYPE, *, force_new: bool = False) -> None:
    context.user_data.pop("awaiting", None)
    user = await sync_and_check_access(update, context)
    if not user:
        return
    config, db, _ = get_deps(context)
    admin_flag = is_admin(int(user["user_id"]), config, db)
    bots = db.list_user_bots(int(user["user_id"]))
    pending = db.count_pending_requests() if admin_flag else 0
    max_mb = db.get_int_setting("max_upload_mb", config.max_upload_mb)
    text = build_welcome_card(
        user,
        bots,
        max_upload_mb=max_mb,
        is_admin=admin_flag,
        pending_count=pending,
    )
    rk = main_reply_kb(is_admin=admin_flag, pending_count=pending) if force_new else None
    await send_or_edit_rich(
        update,
        text,
        reply_markup=rk,
        force_new=force_new,
        view_name="home",
        cleanup_trigger=not force_new and not update.callback_query,
    )


async def show_upload_guide(update: Update, context: ContextTypes.DEFAULT_TYPE, *, force_new: bool = False) -> None:
    user = await sync_and_check_access(update, context)
    if not user:
        return
    context.user_data.pop("awaiting", None)
    config, db, _ = get_deps(context)
    max_mb = db.get_int_setting("max_upload_mb", config.max_upload_mb)
    await send_or_edit_rich(
        update,
        build_upload_guide_card(max_mb),
        force_new=force_new,
        view_name="upload",
        cleanup_trigger=not update.callback_query,
    )


async def show_status(update: Update, context: ContextTypes.DEFAULT_TYPE, *, force_new: bool = False) -> None:
    user = await sync_and_check_access(update, context)
    if not user:
        return
    config, db, pm = get_deps(context)
    admin_flag = is_admin(int(user["user_id"]), config, db)
    text = build_server_status_card(
        pm.get_system_stats(),
        db.get_stats() if admin_flag else None,
        refresh_cb="nav:status",
    )
    await send_or_edit_rich(
        update,
        text,
        force_new=force_new,
        view_name="status",
        cleanup_trigger=not update.callback_query,
    )


async def dispatch_access_request(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    user: dict[str, Any],
    reason: str = "",
) -> None:
    """Create a pending access request and notify all admins with Rich approval tables."""
    config, db, _ = get_deps(context)
    uid = int(user["user_id"])
    req = db.create_access_request(uid, reason=reason)
    default_slots = db.get_int_setting("default_slots", config.default_user_slots)
    admin_html = build_admin_request_card(req, default_slots=default_slots)

    sent_refs: list[dict[str, int]] = []
    for admin_id in config.admin_ids:
        msg = await send_rich(context.bot, admin_id, admin_html)
        if msg is not None:
            sent_refs.append({"chat_id": int(msg.chat_id), "message_id": int(msg.message_id)})

    if sent_refs:
        db.save_request_admin_messages(int(req["id"]), sent_refs)

    db.log_audit(uid, "access_request_created", str(req["id"]), reason[:200])

    confirm_html = (
        r_h("📨 Request Submitted")
        + r_hr()
        + r_table(
            [
                [f"<b>{sc('Request')}</b>", f"<code>#{req['id']}</code>"],
                [f"<b>{sc('Status')}</b>", f"🟡 {sc('Pending Review')}"],
                [f"<b>{sc('Note')}</b>", esc(reason or "Quick request")],
            ],
            headers=["Field", "Details"],
        )
        + r_aside(sc_text("Admins have been notified. You'll receive a message as soon as it is reviewed."))
        + r_btn_rows([[r_btn("🔄 Refresh Status", callback_data="req:refresh", style="primary")]])
    )
    await send_or_edit_rich(
        update,
        confirm_html,
        reply_markup=gate_reply_kb("pending"),
        force_new=True,
        view_name="gate",
        cleanup_trigger=not update.callback_query,
    )


# ── Commands ────────────────────────────────────────────────────────────────────

async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await show_main_menu(update, context, force_new=True)


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = await sync_and_check_access(update, context)
    if not user:
        return
    await send_or_edit_rich(update, build_help_card(), view_name="help", cleanup_trigger=True)


async def status_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await show_status(update, context, force_new=False)


async def cancel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    had_state = context.user_data.pop("awaiting", None)
    if had_state:
        await send_or_edit_rich(
            update,
            r_h("❎ Action Cancelled") + r_hr() + r_aside(sc_text("Ready for your next command or file upload.")),
            force_new=True,
        )
    else:
        await show_main_menu(update, context, force_new=True)


# ── Common Callbacks ────────────────────────────────────────────────────────────

async def common_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.data:
        return
    data = query.data
    tg_user = update.effective_user
    if not tg_user:
        return
    config, db, _ = get_deps(context)

    if data == "nav:home":
        await query.answer()
        await show_main_menu(update, context)
        return

    if data == "req:quick":
        user = db.upsert_user(
            tg_user.id,
            username=tg_user.username or "",
            first_name=tg_user.first_name or "",
            last_name=tg_user.last_name or "",
            is_admin=tg_user.id in config.admin_ids,
        )
        if user["status"] == "banned":
            await query.answer("Your account is restricted.", show_alert=True)
            return
        if user["status"] == "approved":
            await query.answer("Already approved!")
            await show_main_menu(update, context, force_new=True)
            return
        if user["status"] == "pending":
            await query.answer("Already pending review.", show_alert=True)
            return
        await query.answer("Sending request…")
        await dispatch_access_request(update, context, user, reason="Requesting access to host bots.")
        return

    if data == "req:note":
        user = db.upsert_user(
            tg_user.id,
            username=tg_user.username or "",
            first_name=tg_user.first_name or "",
            last_name=tg_user.last_name or "",
            is_admin=tg_user.id in config.admin_ids,
        )
        if user["status"] in {"banned", "approved", "pending"}:
            await query.answer(f"Status: {user['status']}", show_alert=True)
            return
        await query.answer()
        context.user_data["awaiting"] = {"action": "request_note"}
        await send_or_edit_rich(
            update,
            r_h("✍️ Request Note")
            + r_hr()
            + r_aside(sc_text("Send a short message telling admins what bot/script you plan to host."))
            + back_row("req:refresh", "⬅️ Cancel"),
        )
        return

    if data == "req:refresh":
        context.user_data.pop("awaiting", None)
        user = db.get_user(tg_user.id)
        if not user or user["status"] == "approved":
            await query.answer("Approved! 🎉" if user else "")
            await show_main_menu(update, context, force_new=True)
            return
        await query.answer("Refreshed.")
        latest = db.get_latest_request_for_user(tg_user.id)
        await send_or_edit_rich(
            update,
            build_access_gate_card(user, latest_request=latest, support_contact=config.support_contact),
        )
        return

    if data == "nav:verify_join":
        if await check_force_join(update, context, tg_user.id):
            await query.answer("Verified! ✅")
            await show_main_menu(update, context, force_new=True)
        else:
            await query.answer("Please join the channel first.", show_alert=True)
        return

    if data == "nav:upload":
        await query.answer()
        await show_upload_guide(update, context)
        return

    if data == "nav:status":
        await query.answer("Refreshed")
        await show_status(update, context)
        return

    if data == "nav:help":
        await query.answer()
        await send_or_edit_rich(update, build_help_card())
        return


async def handle_quick_request_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle 'Request Access' or 'Check Status' Reply Keyboard button presses."""
    tg_user = update.effective_user
    if not tg_user:
        return
    config, db, _ = get_deps(context)
    user = db.upsert_user(
        tg_user.id,
        username=tg_user.username or "",
        first_name=tg_user.first_name or "",
        last_name=tg_user.last_name or "",
        is_admin=tg_user.id in config.admin_ids,
    )
    if user["status"] == "approved" or is_admin(tg_user.id, config, db):
        await show_main_menu(update, context, force_new=True)
        return
    if user["status"] == "banned":
        await send_or_edit_rich(
            update,
            build_access_gate_card(user, support_contact=config.support_contact),
            reply_markup=gate_reply_kb("banned"),
            force_new=True,
        )
        return
    if user["status"] == "pending":
        latest = db.get_latest_request_for_user(tg_user.id)
        await send_or_edit_rich(
            update,
            build_access_gate_card(user, latest_request=latest, support_contact=config.support_contact),
            reply_markup=gate_reply_kb("pending"),
            force_new=True,
        )
        return
    await dispatch_access_request(update, context, user, reason="Requesting access to host bots.")


async def handle_request_note_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Handle pending access-request note text input. Returns True if consumed."""
    state = context.user_data.get("awaiting")
    if not isinstance(state, dict) or state.get("action") != "request_note":
        return False
    msg = update.effective_message
    tg_user = update.effective_user
    if not msg or not tg_user or not msg.text:
        return False

    context.user_data.pop("awaiting", None)
    config, db, _ = get_deps(context)
    user = db.upsert_user(
        tg_user.id,
        username=tg_user.username or "",
        first_name=tg_user.first_name or "",
        last_name=tg_user.last_name or "",
        is_admin=tg_user.id in config.admin_ids,
    )
    if user["status"] in {"banned", "approved", "pending"}:
        await show_main_menu(update, context, force_new=True)
        return True

    await dispatch_access_request(update, context, user, reason=msg.text.strip())
    return True
