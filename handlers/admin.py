"""Admin panel handlers using Bot API 10.3 Rich Messages, native tables, and minimal controls."""

from __future__ import annotations

import asyncio
import logging

from telegram import Update
from telegram.constants import ChatMemberStatus
from telegram.error import Forbidden, RetryAfter, TelegramError
from telegram.ext import ContextTypes

from handlers.common import get_deps, is_admin, resolve_invite_url
from ui import (
    back_row,
    build_admin_home_card,
    build_admin_request_card,
    build_admin_user_card,
    build_server_status_card,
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
    user_display_link,
)

logger = logging.getLogger(__name__)
PAGE_SIZE = 6


async def _ensure_admin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    tg_user = update.effective_user
    if not tg_user:
        return False
    config, db, _ = get_deps(context)
    if is_admin(tg_user.id, config, db):
        return True
    if update.callback_query:
        await update.callback_query.answer("Admins only.", show_alert=True)
    elif update.effective_chat:
        await send_rich(context.bot, int(update.effective_chat.id), r_h("🚫 Admins Only"))
    return False


async def admin_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _ensure_admin(update, context):
        return
    await show_admin_home(update, context, force_new=False)


async def show_admin_home(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    force_new: bool = False,
) -> None:
    context.user_data.pop("awaiting", None)
    _, db, pm = get_deps(context)
    stats = db.get_stats()
    sys_stats = pm.get_system_stats()
    fj = db.get_setting("force_join_channel", "").strip()
    auto_app = db.get_bool_setting("auto_approve", False)
    maint = db.get_bool_setting("maintenance_mode", False)
    html_text = build_admin_home_card(stats, sys_stats, fj=fj, auto_app=auto_app, maint=maint)
    rk = main_reply_kb(is_admin=True, pending_count=stats["pending_requests"]) if force_new else None
    await send_or_edit_rich(
        update,
        html_text,
        reply_markup=rk,
        force_new=force_new,
        view_name="admin",
        cleanup_trigger=not update.callback_query,
    )


# ── Access Request Resolution ───────────────────────────────────────────────────

async def _notify_user_decision(
    context: ContextTypes.DEFAULT_TYPE,
    *,
    user_id: int,
    decision: str,
    slots: int | None = None,
) -> None:
    config, db, _ = get_deps(context)
    max_mb = db.get_int_setting("max_upload_mb", config.max_upload_mb)

    if decision == "approved":
        html_text = (
            r_h("🎉 Access Approved!")
            + r_hr()
            + r_table(
                [
                    [f"<b>{sc('Bot Slots')}</b>", f"<code>{slots or config.default_user_slots}</code>"],
                    [f"<b>{sc('Max Upload')}</b>", f"<code>{max_mb} MB</code>"],
                    [f"<b>{sc('Runtimes')}</b>", "🐍 ᴘʏᴛʜᴏɴ 3 · 🟨 ɴᴏᴅᴇ.ᴊs"],
                ],
                headers=["Plan", "Details"],
            )
            + r_aside(sc_text("Send a .py, .js, or .zip file anytime to deploy your first bot!"))
            + r_btn_rows([[r_btn("🚀 Open Dashboard", callback_data="nav:home", style="success")]])
        )
        rk = main_reply_kb(is_admin=False)
    elif decision == "rejected":
        html_text = (
            r_h("❌ Request Declined")
            + r_hr()
            + r_aside(sc_text("Your access request was declined. You may request again with more details."))
            + r_btn_rows([[r_btn("📨 Request Again", callback_data="req:note", style="primary")]])
        )
        rk = gate_reply_kb("rejected")
    elif decision == "banned":
        html_text = r_h("🚫 Account Banned") + r_hr() + r_aside(sc_text("Your access has been restricted by an admin."))
        rk = gate_reply_kb("banned")
    else:
        html_text = (
            r_h("↩️ Access Revoked")
            + r_hr()
            + r_aside(sc_text("Your hosting authorization has been paused by an admin."))
            + r_btn_rows([[r_btn("📨 Request Again", callback_data="req:note", style="primary")]])
        )
        rk = gate_reply_kb("rejected")

    await send_rich(context.bot, user_id, html_text, reply_markup=rk)


async def req_admin_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.data:
        return
    if not await _ensure_admin(update, context):
        return
    admin = update.effective_user
    assert admin is not None
    _, db, _ = get_deps(context)

    parts = query.data.split(":")
    if len(parts) < 3:
        await query.answer()
        return

    action = parts[1]
    req_id = int(parts[2])
    slots = int(parts[3]) if action == "app" and len(parts) > 3 and parts[3].isdigit() else None
    decision = {"app": "approved", "rej": "rejected", "ban": "banned"}.get(action)
    if not decision:
        await query.answer()
        return

    resolved = db.resolve_access_request(req_id, decision, reviewed_by=admin.id, slots=slots)
    if not resolved:
        await query.answer("Already processed.", show_alert=True)
        existing = db.get_access_request(req_id)
        if existing:
            await send_or_edit_rich(
                update,
                build_admin_request_card(existing, include_actions=False, nav_row=[r_btn("📨 Queue", callback_data="adm:reqs:0", style="link")]),
            )
        return

    target_uid = int(resolved["user_id"])
    admin_link = user_display_link(admin.id, admin.first_name or "", admin.username or "")
    extra = f" · <code>{resolved['max_slots']}</code> {sc('slots')}" if decision == "approved" else ""
    decision_note = f"⚖️ <b>{sc(decision)}</b>{extra} {sc('by')} {admin_link}"

    updated_card = build_admin_request_card(resolved, decision_note=decision_note, include_actions=False)
    for ref in resolved.get("admin_messages") or []:
        from ui import edit_rich

        await edit_rich(context.bot, int(ref["chat_id"]), int(ref["message_id"]), updated_card)

    await send_or_edit_rich(
        update,
        build_admin_request_card(
            resolved,
            decision_note=decision_note,
            include_actions=False,
            nav_row=[r_btn("📨 Pending Queue", callback_data="adm:reqs:0", style="primary")],
        ),
    )

    db.log_audit(admin.id, f"request_{decision}", str(target_uid), f"req=#{req_id} slots={resolved.get('max_slots')}")
    await _notify_user_decision(
        context,
        user_id=target_uid,
        decision=decision,
        slots=int(resolved["max_slots"]) if decision == "approved" else None,
    )
    await query.answer(f"Request #{req_id} {decision}!")


# ── Admin Subviews ──────────────────────────────────────────────────────────────

async def admin_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.data:
        return
    if not await _ensure_admin(update, context):
        return

    config, db, pm = get_deps(context)
    admin = update.effective_user
    assert admin is not None
    data = query.data
    parts = data.split(":")

    if data in {"adm:home", "adm:refresh"}:
        await query.answer("Refreshed 🔄" if data == "adm:refresh" else None)
        await show_admin_home(update, context)
        return

    if data == "adm:stats":
        await query.answer("Refreshed")
        text = build_server_status_card(
            pm.get_system_stats(),
            db.get_stats(),
            title="📊 System Overview",
            refresh_cb="adm:stats",
            back_cb="adm:home",
        )
        await send_or_edit_rich(update, text)
        return

    if parts[1] == "reqs":
        offset = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
        await query.answer()
        total = db.count_pending_requests()
        if total == 0:
            await send_or_edit_rich(
                update,
                r_h("📨 Pending Requests") + r_hr() + r_aside(sc_text("✅ Inbox zero — no pending requests.")) + back_row("adm:home", "⬅️ Admin"),
            )
            return
        offset = min(offset, max(0, total - 1))
        req = db.list_pending_requests(limit=1, offset=offset)[0]
        default_slots = db.get_int_setting("default_slots", config.default_user_slots)
        nav: list[str] = []
        if offset > 0:
            nav.append(r_btn("◀️ Prev", callback_data=f"adm:reqs:{offset - 1}"))
        if offset + 1 < total:
            nav.append(r_btn("Next ▶️", callback_data=f"adm:reqs:{offset + 1}"))
        nav.append(r_btn("⬅️ Admin", callback_data="adm:home", style="link"))
        card = build_admin_request_card(
            req,
            default_slots=default_slots,
            queue_label=f"Request {offset + 1} of {total}",
            nav_row=nav,
        )
        await send_or_edit_rich(update, card)
        return

    if parts[1] == "users":
        flt = parts[2] if len(parts) > 2 else "all"
        offset = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
        await query.answer()
        await _render_users_list(update, context, flt=flt, offset=offset)
        return

    if data == "adm:usearch":
        await query.answer()
        context.user_data["awaiting"] = {"action": "admin_user_search"}
        await send_or_edit_rich(
            update,
            r_h("🔎 Search Users") + r_hr() + r_aside(sc_text("Send a numeric ID, @username, or first name.")) + back_row("adm:users:all:0", "⬅️ Cancel"),
        )
        return

    if parts[1] == "uview":
        await query.answer()
        await _render_user_detail(update, context, int(parts[2]))
        return

    if parts[1] == "uact":
        uid = int(parts[2])
        act = parts[3]
        target = db.get_user(uid)
        if not target:
            await query.answer("User not found.", show_alert=True)
            return
        if target.get("is_admin") and act in {"ban", "revoke"}:
            await query.answer("Cannot ban/revoke an admin.", show_alert=True)
            return
        if act == "approve":
            db.set_user_status(uid, "approved", reviewed_by=admin.id)
            await _notify_user_decision(context, user_id=uid, decision="approved", slots=int(target["max_slots"]))
            db.log_audit(admin.id, "user_approved", str(uid))
            await query.answer("Approved ✅")
        elif act == "revoke":
            db.set_user_status(uid, "rejected", reviewed_by=admin.id)
            await _notify_user_decision(context, user_id=uid, decision="revoked")
            db.log_audit(admin.id, "user_revoked", str(uid))
            await query.answer("Revoked")
        elif act == "ban":
            for b in db.list_user_bots(uid):
                if pm.is_bot_alive(b):
                    await pm.stop_bot(b["id"])
            db.set_user_status(uid, "banned", reviewed_by=admin.id, ban_reason="Banned by administrator")
            await _notify_user_decision(context, user_id=uid, decision="banned")
            db.log_audit(admin.id, "user_banned", str(uid))
            await query.answer("Banned & bots stopped")
        await _render_user_detail(update, context, uid)
        return

    if parts[1] == "uslot":
        uid = int(parts[2])
        delta = int(parts[3])
        target = db.get_user(uid)
        if not target:
            await query.answer("User not found.", show_alert=True)
            return
        new_slots = max(0, int(target["max_slots"]) + delta)
        db.set_user_slots(uid, new_slots)
        db.log_audit(admin.id, "user_slots_changed", str(uid), f"slots={new_slots}")
        await query.answer(f"Slots: {new_slots}")
        await _render_user_detail(update, context, uid)
        return

    if parts[1] == "ubots":
        uid = int(parts[2])
        await query.answer()
        bots = db.list_user_bots(uid)
        trows = [[f"<b>{esc(b['name'])}</b>", "🐍" if b["runtime"] == "python" else "🟨", sc(b["status"].title())] for b in bots]
        btns = [[r_btn(f"{'🟢' if b['status'] == 'running' else '🔴'} {b['name']}", callback_data=f"bot:view:{b['id']}", small_caps=False)] for b in bots]
        btns.append([r_btn("⬅️ User", callback_data=f"adm:uview:{uid}", style="link")])
        body = r_table(trows, headers=["Bot", "Lang", "Status"]) if bots else r_aside(sc("No bots deployed."))
        await send_or_edit_rich(update, r_h(f"🤖 Bots · {uid}") + r_hr() + body + r_btn_rows(btns))
        return

    if parts[1] == "bots":
        flt = parts[2] if len(parts) > 2 else "all"
        offset = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
        await query.answer()
        await _render_all_bots(update, context, flt=flt, offset=offset)
        return

    if data == "adm:settings":
        await query.answer()
        await _render_settings(update, context)
        return

    if parts[1] == "set":
        sub = parts[2]
        if sub == "toggle_auto":
            curr = db.get_bool_setting("auto_approve", False)
            db.set_setting("auto_approve", "0" if curr else "1")
            await query.answer(f"Auto-Approve {'OFF' if curr else 'ON'}")
        elif sub == "toggle_maint":
            curr = db.get_bool_setting("maintenance_mode", False)
            db.set_setting("maintenance_mode", "0" if curr else "1")
            await query.answer(f"Maintenance {'OFF' if curr else 'ON'}")
        elif sub == "slot":
            delta = int(parts[3])
            curr = db.get_int_setting("default_slots", config.default_user_slots)
            nxt = max(1, min(50, curr + delta))
            db.set_setting("default_slots", str(nxt))
            await query.answer(f"Default slots: {nxt}")
        await _render_settings(update, context)
        return

    if data == "adm:fj":
        await query.answer()
        await _render_force_join(update, context)
        return

    if data == "adm:fjset":
        await query.answer()
        context.user_data["awaiting"] = {"action": "admin_fj_channel"}
        await send_or_edit_rich(
            update,
            r_h("📢 Set Force-Join")
            + r_hr()
            + r_aside(sc_text("Send channel <code>@username</code> or numeric ID (<code>-100...</code>). Bot must be Admin there."))
            + back_row("adm:fj", "⬅️ Cancel"),
        )
        return

    if data == "adm:fjurl":
        await query.answer()
        context.user_data["awaiting"] = {"action": "admin_fj_url"}
        await send_or_edit_rich(
            update,
            r_h("🔗 Set Invite URL") + r_hr() + r_aside(sc_text("Send the full <code>https://t.me/...</code> link.")) + back_row("adm:fj", "⬅️ Cancel"),
        )
        return

    if data == "adm:fjoff":
        db.set_setting("force_join_channel", "")
        db.set_setting("force_join_invite_url", "")
        db.log_audit(admin.id, "force_join_disabled")
        await query.answer("Disabled")
        await _render_force_join(update, context)
        return

    if data == "adm:fjtest":
        channel = db.get_setting("force_join_channel", "").strip()
        if not channel:
            await query.answer("No channel configured.", show_alert=True)
            return
        chat_ref: str | int = int(channel) if channel.lstrip("-").isdigit() else channel
        try:
            me = await context.bot.get_me()
            member = await context.bot.get_chat_member(chat_id=chat_ref, user_id=me.id)
            ok = member.status in {ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER}
            await query.answer("✅ Bot is Admin!" if ok else f"⚠️ Status: {member.status}. Make it Admin!", show_alert=True)
        except TelegramError as exc:
            await query.answer(f"❌ {str(exc)[:180]}", show_alert=True)
        return

    if data == "adm:bc":
        await query.answer()
        context.user_data["awaiting"] = {"action": "admin_broadcast_compose"}
        await send_or_edit_rich(
            update,
            r_h("📣 Broadcast")
            + r_hr()
            + r_aside(sc_text("Send text (HTML supported) or photo/document with caption. You'll confirm before sending."))
            + back_row("adm:home", "⬅️ Cancel"),
        )
        return

    if parts[1] == "bcsend":
        scope = parts[2] if len(parts) > 2 else "approved"
        payload = context.user_data.pop("bc_payload", None)
        if not payload:
            await query.answer("Expired. Compose again.", show_alert=True)
            await show_admin_home(update, context)
            return
        recipients = db.get_broadcast_recipients(scope)
        await query.answer(f"Sending to {len(recipients)}…")
        await send_or_edit_rich(
            update,
            r_h("📣 Broadcasting…") + r_hr() + r_table([[f"<b>{sc('Target')}</b>", f"<code>{len(recipients)}</code> ({sc(scope)})"]]),
        )
        sent = blocked = failed = 0
        for uid in recipients:
            try:
                await context.bot.copy_message(chat_id=uid, from_chat_id=int(payload["chat_id"]), message_id=int(payload["message_id"]))
                sent += 1
            except RetryAfter as exc:
                await asyncio.sleep(float(exc.retry_after) + 0.5)
                try:
                    await context.bot.copy_message(chat_id=uid, from_chat_id=int(payload["chat_id"]), message_id=int(payload["message_id"]))
                    sent += 1
                except TelegramError:
                    failed += 1
            except Forbidden:
                blocked += 1
            except TelegramError:
                failed += 1
            await asyncio.sleep(0.05)

        db.log_audit(admin.id, "broadcast_sent", scope, f"sent={sent} blocked={blocked} failed={failed}")
        await send_or_edit_rich(
            update,
            r_h("📣 Broadcast Complete")
            + r_hr()
            + r_table(
                [
                    [f"✅ {sc('Delivered')}", f"<code>{sent}</code>"],
                    [f"🚫 {sc('Blocked')}", f"<code>{blocked}</code>"],
                    [f"⚠️ {sc('Failed')}", f"<code>{failed}</code>"],
                ],
                headers=["Result", "Count"],
            )
            + back_row("adm:home", "⬅️ Admin"),
        )
        return


async def _render_users_list(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    flt: str = "all",
    offset: int = 0,
    search: str | None = None,
) -> None:
    _, db, _ = get_deps(context)
    total = db.count_users(status=flt, search=search)
    users = db.list_users(status=flt, search=search, limit=PAGE_SIZE, offset=offset)

    trows = []
    btns: list[list[str]] = [
        [
            r_btn("All", callback_data="adm:users:all:0", style="primary" if flt == "all" else None),
            r_btn("Approved", callback_data="adm:users:approved:0", style="success" if flt == "approved" else None),
            r_btn("Pending", callback_data="adm:users:pending:0", style="danger" if flt == "pending" else None),
            r_btn("Banned", callback_data="adm:users:banned:0"),
        ]
    ]
    pair: list[str] = []
    for u in users:
        badge = "👑" if u.get("is_admin") else {"approved": "✅", "pending": "🟡", "banned": "🚫", "rejected": "❌"}.get(u["status"], "⚪")
        name = (u.get("username") and f"@{u['username']}") or u.get("first_name") or str(u["user_id"])
        trows.append([f"{badge} {esc(name)}", f"<code>{u['user_id']}</code>", f"<code>{u['max_slots']}</code>"])
        short = name if len(name) <= 13 else name[:12] + "…"
        pair.append(r_btn(f"{badge} {short}", callback_data=f"adm:uview:{u['user_id']}", small_caps=False))
        if len(pair) == 2:
            btns.append(pair)
            pair = []
    if pair:
        btns.append(pair)

    nav: list[str] = []
    if not search and offset > 0:
        nav.append(r_btn("◀️ Prev", callback_data=f"adm:users:{flt}:{max(0, offset - PAGE_SIZE)}"))
    if not search and offset + PAGE_SIZE < total:
        nav.append(r_btn("Next ▶️", callback_data=f"adm:users:{flt}:{offset + PAGE_SIZE}"))
    if nav:
        btns.append(nav)
    btns.append([r_btn("🔎 Search", callback_data="adm:usearch", style="primary"), r_btn("⬅️ Admin", callback_data="adm:home", style="link")])

    body = r_table(trows, headers=["User", "ID", "Slots"], aligns=["left", "right", "right"], caption=f"{total} user(s)") if trows else r_aside(sc("No users matched."))
    title = f"👥 {sc('Users')} · {esc(search)}" if search else f"👥 {sc(f'Users ({flt})')}"
    await send_or_edit_rich(
        update,
        r_h(title, small_caps=False) + r_hr() + body + r_btn_rows(btns),
        force_new=False,
        view_name="admin",
        cleanup_trigger=bool(search),
    )


async def _render_user_detail(update: Update, context: ContextTypes.DEFAULT_TYPE, uid: int) -> None:
    _, db, pm = get_deps(context)
    user = db.get_user(uid)
    if not user:
        await send_or_edit_rich(update, r_h("⚠️ Not Found") + back_row("adm:users:all:0", "⬅️ Users"))
        return
    bots = db.list_user_bots(uid)
    running = sum(1 for b in bots if pm.is_bot_alive(b))
    await send_or_edit_rich(update, build_admin_user_card(user, len(bots), running))


async def _render_all_bots(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    flt: str = "all",
    offset: int = 0,
) -> None:
    _, db, pm = get_deps(context)
    total = db.count_bots(status=flt)
    bots = db.list_all_bots(status=flt, limit=PAGE_SIZE, offset=offset)

    trows = []
    btns: list[list[str]] = [
        [
            r_btn("All", callback_data="adm:bots:all:0", style="primary" if flt == "all" else None),
            r_btn("Live", callback_data="adm:bots:running:0", style="success" if flt == "running" else None),
            r_btn("Stopped", callback_data="adm:bots:stopped:0"),
            r_btn("Crashed", callback_data="adm:bots:crashed:0", style="danger" if flt == "crashed" else None),
        ]
    ]
    pair: list[str] = []
    for b in bots:
        alive = pm.is_bot_alive(b)
        icon = "🟢" if alive else ("💥" if b["status"] == "crashed" else "🔴")
        owner = b.get("owner_username") or b.get("owner_name") or str(b["user_id"])
        trows.append([f"{icon} <b>{esc(b['name'])}</b>", "🐍" if b["runtime"] == "python" else "🟨", esc(owner)])
        short = b["name"] if len(b["name"]) <= 13 else b["name"][:12] + "…"
        pair.append(r_btn(f"{icon} {short}", callback_data=f"bot:view:{b['id']}", small_caps=False))
        if len(pair) == 2:
            btns.append(pair)
            pair = []
    if pair:
        btns.append(pair)

    nav: list[str] = []
    if offset > 0:
        nav.append(r_btn("◀️ Prev", callback_data=f"adm:bots:{flt}:{max(0, offset - PAGE_SIZE)}"))
    if offset + PAGE_SIZE < total:
        nav.append(r_btn("Next ▶️", callback_data=f"adm:bots:{flt}:{offset + PAGE_SIZE}"))
    if nav:
        btns.append(nav)
    btns.append([r_btn("⬅️ Admin", callback_data="adm:home", style="link")])

    body = r_table(trows, headers=["Bot", "Lang", "Owner"], caption=f"{total} bot(s)") if trows else r_aside(sc("No bots in this filter."))
    await send_or_edit_rich(update, r_h(f"🤖 All Bots ({esc(flt)})") + r_hr() + body + r_btn_rows(btns))


async def _render_settings(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    config, db, _ = get_deps(context)
    auto_approve = db.get_bool_setting("auto_approve", False)
    maint = db.get_bool_setting("maintenance_mode", False)
    default_slots = db.get_int_setting("default_slots", config.default_user_slots)
    table = r_table(
        [
            [f"<b>{sc('Auto-Approve')}</b>", sc("ON") if auto_approve else f"🔒 {sc('OFF')}"],
            [f"<b>{sc('Maintenance')}</b>", f"🛠 {sc('ON')}" if maint else f"🟢 {sc('OFF')}"],
            [f"<b>{sc('Default Slots')}</b>", f"<code>{default_slots}</code>"],
            [f"<b>{sc('Max Upload / RAM')}</b>", f"<code>{db.get_int_setting('max_upload_mb', config.max_upload_mb)} MB</code> / <code>{db.get_int_setting('max_bot_ram_mb', config.max_bot_ram_mb)} MB</code>"],
        ],
        headers=["Setting", "Value"],
    )
    btns = [
        [
            r_btn(f"Auto: {'ON' if auto_approve else 'OFF'}", callback_data="adm:set:toggle_auto", style="success" if auto_approve else None),
            r_btn(f"Maint: {'ON' if maint else 'OFF'}", callback_data="adm:set:toggle_maint", style="danger" if maint else None),
        ],
        [
            r_btn("➖ Slot", callback_data="adm:set:slot:-1"),
            r_btn("➕ Slot", callback_data="adm:set:slot:1", style="primary"),
        ],
        [r_btn("⬅️ Admin", callback_data="adm:home", style="link")],
    ]
    await send_or_edit_rich(update, r_h("⚙️ Settings") + r_hr() + table + r_btn_rows(btns))


async def _render_force_join(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    _, db, _ = get_deps(context)
    channel = db.get_setting("force_join_channel", "").strip()
    invite = db.get_setting("force_join_invite_url", "").strip()
    resolved = resolve_invite_url(channel, invite) if channel else None
    table = r_table(
        [
            [f"<b>{sc('Channel')}</b>", f"<code>{esc(channel or sc('Disabled'))}</code>"],
            [f"<b>{sc('Invite URL')}</b>", f"<code>{esc(resolved or sc('Not set'))}</code>"],
        ],
        headers=["Field", "Value"],
    )
    btns = [
        [r_btn("✏️ Set Channel", callback_data="adm:fjset", style="primary"), r_btn("🔗 Invite URL", callback_data="adm:fjurl")],
        [r_btn("🧪 Test Admin", callback_data="adm:fjtest", style="success"), r_btn("🚫 Disable", callback_data="adm:fjoff", style="danger")],
        [r_btn("⬅️ Admin", callback_data="adm:home", style="link")],
    ]
    await send_or_edit_rich(update, r_h("📢 Force-Join") + r_hr() + table + r_btn_rows(btns))


async def handle_admin_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Consume text/media input for admin wizards. Returns True if consumed."""
    state = context.user_data.get("awaiting")
    if not isinstance(state, dict):
        return False
    action = state.get("action", "")
    if not action.startswith("admin_"):
        return False
    tg_user = update.effective_user
    msg = update.effective_message
    if not tg_user or not msg:
        return False
    config, db, _ = get_deps(context)
    if not is_admin(tg_user.id, config, db):
        context.user_data.pop("awaiting", None)
        return False

    context.user_data.pop("awaiting", None)

    if action == "admin_user_search" and msg.text:
        await _render_users_list(update, context, flt="all", offset=0, search=msg.text.strip())
        return True

    if action == "admin_fj_channel" and msg.text:
        ch = msg.text.strip()
        db.set_setting("force_join_channel", ch)
        db.log_audit(tg_user.id, "force_join_set", ch)
        await send_or_edit_rich(
            update,
            r_h("✅ Force-Join Updated") + r_hr() + r_table([[f"<b>{sc('Channel')}</b>", f"<code>{esc(ch)}</code>"]]) + back_row("adm:fj", "📢 Force-Join"),
            view_name="admin",
            cleanup_trigger=True,
        )
        return True

    if action == "admin_fj_url" and msg.text:
        url = msg.text.strip()
        if not url.startswith(("https://t.me/", "http://t.me/")):
            await send_or_edit_rich(
                update,
                r_h("⚠️ Invalid URL") + r_hr() + r_aside(sc_text("Must start with <code>https://t.me/</code>.")) + back_row("adm:fj", "📢 Force-Join"),
                view_name="admin",
                cleanup_trigger=True,
            )
            return True
        db.set_setting("force_join_invite_url", url)
        await send_or_edit_rich(
            update,
            r_h("✅ Invite URL Saved") + r_hr() + r_aside(esc(url)) + back_row("adm:fj", "📢 Force-Join"),
            view_name="admin",
            cleanup_trigger=True,
        )
        return True

    if action == "admin_broadcast_compose":
        context.user_data["bc_payload"] = {"chat_id": int(msg.chat_id), "message_id": int(msg.message_id)}
        approved_cnt = len(db.get_broadcast_recipients("approved"))
        all_cnt = len(db.get_broadcast_recipients("all"))
        btns = [
            [
                r_btn(f"✅ Approved ({approved_cnt})", callback_data="adm:bcsend:approved", style="success"),
                r_btn(f"🌍 All ({all_cnt})", callback_data="adm:bcsend:all", style="primary"),
            ],
            [r_btn("Cancel", callback_data="adm:home", style="link")],
        ]
        await send_rich(
            context.bot,
            int(msg.chat_id),
            r_h("📣 Confirm Broadcast") + r_hr() + r_aside(sc_text("Your message above will be sent verbatim. Choose audience:")) + r_btn_rows(btns),
        )
        return True

    return False
