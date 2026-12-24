"""User bot-management handlers using Bot API 10.3 Rich Messages, native tables, and minimal controls."""

from __future__ import annotations

import logging
import os
import tempfile
from pathlib import Path
from typing import Any

from telegram import Update
from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from handlers.common import get_deps, is_admin, show_upload_guide, sync_and_check_access
from process_manager import ArchiveError, ProcessError, list_entrypoints, parse_env_text, summarize_last_error
from ui import (
    back_row,
    build_bot_config_card,
    build_bot_detail_card,
    build_confirm_delete_card,
    build_env_card,
    build_logs_card,
    build_my_bots_card,
    clip,
    delete_msg_quietly,
    edit_rich,
    esc,
    r_aside,
    r_btn,
    r_btn_rows,
    r_code,
    r_h,
    r_hr,
    r_table,
    runtime_badge,
    sc,
    sc_text,
    send_or_edit_rich,
    send_rich,
)

logger = logging.getLogger(__name__)
ALLOWED_EXTENSIONS = (".py", ".js", ".mjs", ".cjs", ".zip")


def _can_manage_bot(bot: dict[str, Any] | None, user_id: int, config: Any, db: Any) -> bool:
    if not bot:
        return False
    return int(bot["user_id"]) == user_id or is_admin(user_id, config, db)


async def render_bot_panel(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    bot_id: str,
    *,
    force_new: bool = False,
    notice: str = "",
) -> None:
    config, db, pm = get_deps(context)
    tg_user = update.effective_user
    if not tg_user:
        return
    bot = db.get_bot(bot_id)
    if not _can_manage_bot(bot, tg_user.id, config, db):
        await send_or_edit_rich(
            update,
            r_h("⚠️ Not Found") + r_hr() + r_aside("Bot not found or access denied.") + back_row("nav:mybots", "⬅️ My Bots"),
            force_new=force_new,
        )
        return
    assert bot is not None

    alive = pm.is_bot_alive(bot)
    if bot["status"] == "running" and not alive:
        bot = db.update_bot(bot_id, status="crashed", pid=None, pid_create_time=None) or bot
    metrics = pm.get_bot_metrics(bot)
    env_count = len(db.get_bot_env(bot_id))
    admin_view = int(bot["user_id"]) != tg_user.id

    html_text = build_bot_detail_card(
        bot,
        metrics=metrics,
        env_count=env_count,
        show_owner=admin_view,
        is_admin_view=admin_view,
        notice=notice,
    )
    await send_or_edit_rich(
        update,
        html_text,
        force_new=force_new,
        view_name="bot",
        view_ref=bot_id,
    )


async def mybots_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = await sync_and_check_access(update, context)
    if not user:
        return
    await show_my_bots(update, context, user, force_new=False)


async def upload_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await show_upload_guide(update, context, force_new=False)


async def show_my_bots(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    user: dict[str, Any],
    *,
    flt: str = "all",
    force_new: bool = False,
) -> None:
    config, db, pm = get_deps(context)
    uid = int(user["user_id"])
    clean_flt = flt if flt in {"all", "live", "crashed"} else "all"
    bots = db.list_user_bots(uid)
    for idx, bot in enumerate(bots):
        if bot["status"] == "running":
            if not pm.is_bot_alive(bot):
                bot = db.update_bot(bot["id"], status="crashed", pid=None, pid_create_time=None) or bot
                bots[idx] = {**bot, "_last_error": summarize_last_error(pm.read_log_tail(bot, lines=25))}
            else:
                bots[idx] = {**bot, "_mem_bytes": pm.get_bot_metrics(bot)["memory_bytes"]}
        elif bot["status"] in {"crashed", "error"}:
            bots[idx] = {**bot, "_last_error": summarize_last_error(pm.read_log_tail(bot, lines=25))}

    admin_flag = is_admin(uid, config, db)
    slots_text = "∞" if admin_flag else f"{len(bots)}/{user['max_slots']}"
    await send_or_edit_rich(
        update,
        build_my_bots_card(bots, slots_text=slots_text, flt=clean_flt),
        force_new=force_new,
        view_name="mybots",
        view_ref=clean_flt,
        cleanup_trigger=not update.callback_query,
    )


# ── File Upload & Update ────────────────────────────────────────────────────────

def _progress_card(title: str, filename: str, step: str) -> str:
    return (
        r_h(f"⏳ {esc(title)}")
        + r_hr()
        + r_table([[f"<b>{sc('File')}</b>", f"<code>{esc(filename)}</code>"], [f"<b>{sc('Step')}</b>", step]])
    )


async def handle_document_upload(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    tg_user = update.effective_user
    if not msg or not msg.document or not tg_user:
        return

    user = await sync_and_check_access(update, context)
    if not user:
        return

    config, db, pm = get_deps(context)
    doc = msg.document
    filename = doc.file_name or "script.py"
    if not filename.lower().endswith(ALLOWED_EXTENSIONS):
        await send_rich(
            context.bot,
            int(msg.chat_id),
            r_h("⚠️ Unsupported File")
            + r_hr()
            + r_aside(sc_text(f"Received <code>{esc(filename)}</code>. Upload <code>.py</code>, <code>.js</code>, or <code>.zip</code>.")),
        )
        return

    max_mb = db.get_int_setting("max_upload_mb", config.max_upload_mb)
    if doc.file_size and doc.file_size > max_mb * 1024 * 1024:
        await send_rich(
            context.bot,
            int(msg.chat_id),
            r_h("⚠️ File Too Large") + r_hr() + r_aside(sc_text(f"Max allowed size is <code>{max_mb} MB</code>.")),
        )
        return

    state = context.user_data.get("awaiting")
    updating_bot_id: str | None = None
    if isinstance(state, dict) and state.get("action") == "update_bot_files":
        candidate_id = str(state.get("bot_id", ""))
        if _can_manage_bot(db.get_bot(candidate_id), tg_user.id, config, db):
            updating_bot_id = candidate_id
        context.user_data.pop("awaiting", None)

    admin_flag = is_admin(tg_user.id, config, db)
    if not updating_bot_id and not admin_flag:
        used_slots = db.count_user_bots(tg_user.id)
        max_slots = int(user["max_slots"])
        if used_slots >= max_slots:
            await send_rich(
                context.bot,
                int(msg.chat_id),
                r_h("📦 Slot Limit Reached")
                + r_hr()
                + r_aside(f"{sc('Using')} <code>{used_slots}/{max_slots}</code> {sc('slots. Delete an unused bot or ask an admin for more slots.')}")
                + r_btn_rows([[r_btn("🤖 My Bots", callback_data="nav:mybots", style="primary")]]),
            )
            return

    action_label = "Updating Files" if updating_bot_id else "Deploying Bot"
    prev_panel = db.get_user_panel(tg_user.id)
    if prev_panel and int(prev_panel["chat_id"]) == int(msg.chat_id):
        await delete_msg_quietly(context.bot, int(msg.chat_id), int(prev_panel["message_id"]))
    status_msg = await send_rich(
        context.bot,
        int(msg.chat_id),
        _progress_card(action_label, filename, sc("1/3 · Downloading from Telegram…")),
    )
    if status_msg:
        db.set_user_panel(tg_user.id, int(status_msg.chat_id), int(status_msg.message_id), view_name="upload")

    tmp_fd, tmp_name = tempfile.mkstemp(prefix="upload_", suffix=Path(filename).suffix, dir=str(config.tmp_dir))
    os.close(tmp_fd)
    tmp_path = Path(tmp_name)

    async def update_status(html_text: str) -> None:
        if status_msg:
            edited = await edit_rich(context.bot, int(status_msg.chat_id), int(status_msg.message_id), html_text)
            if edited is not None:
                return
        sent = await send_rich(context.bot, int(msg.chat_id), html_text)
        if sent:
            db.set_user_panel(tg_user.id, int(sent.chat_id), int(sent.message_id), view_name="upload")

    try:
        tg_file = await context.bot.get_file(doc.file_id)
        await tg_file.download_to_drive(custom_path=str(tmp_path))

        await update_status(_progress_card(action_label, filename, sc("2/3 · Extracting & detecting runtime…")))

        if updating_bot_id:
            bot, notices = await pm.update_bot_files(
                updating_bot_id, uploaded_path=tmp_path, original_filename=filename
            )
            db.log_audit(tg_user.id, "bot_files_updated", bot["id"], filename)
        else:
            bot, notices = await pm.prepare_new_bot(
                user_id=tg_user.id, uploaded_path=tmp_path, original_filename=filename
            )
            db.log_audit(tg_user.id, "bot_created", bot["id"], filename)

        manifest = "requirements.txt" if bot["runtime"] == "python" else "package.json"
        step = (
            f"3/3 · {sc('Installing')} <code>{manifest}</code>…"
            if pm.has_dependency_manifest(bot)
            else sc("3/3 · Scanning imports & installing dependencies…")
        )
        await update_status(_progress_card(action_label, filename, step))
        ok_deps, deps_msg = await pm.install_dependencies(bot["id"])
        dep_notice = f"✅ {esc(deps_msg)}" if ok_deps else f"⚠️ {sc('Deps warning')}: {esc(clip(deps_msg, 180))}"

        bot = db.get_bot(bot["id"]) or bot
        metrics = pm.get_bot_metrics(bot)
        env_count = len(db.get_bot_env(bot["id"]))
        tag = sc("Updated!") if updating_bot_id else sc("Deployed!")
        notice_str = f"{tag} {esc(' · '.join(notices))} · {dep_notice}"
        final_card = build_bot_detail_card(bot, metrics=metrics, env_count=env_count, notice=notice_str)
        await update_status(final_card)
        if status_msg:
            db.set_user_panel(tg_user.id, int(status_msg.chat_id), int(status_msg.message_id), view_name="bot", view_ref=bot["id"])
    except (ArchiveError, ProcessError) as exc:
        await update_status(r_h("❌ Deploy Failed") + r_hr() + r_aside(esc(str(exc))))
    except TelegramError as exc:
        logger.warning("Telegram download error for %s: %s", filename, exc)
        await update_status(
            r_h("❌ Download Failed") + r_hr() + r_aside(f"{esc(str(exc))} ({sc('Telegram Bot API limit')}: 20 MB)")
        )
    except Exception as exc:
        logger.exception("Unexpected error during upload of %s", filename)
        await update_status(r_h("❌ Unexpected Error") + r_hr() + r_aside(esc(str(exc))))
    finally:
        tmp_path.unlink(missing_ok=True)


# ── Bot Callbacks ───────────────────────────────────────────────────────────────

async def bot_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.data:
        return
    tg_user = update.effective_user
    if not tg_user:
        return

    user = await sync_and_check_access(update, context)
    if not user:
        await query.answer()
        return

    config, db, pm = get_deps(context)
    data = query.data

    if data == "nav:mybots" or data.startswith("nav:mybots:"):
        flt = data.split(":", 2)[2] if data.count(":") >= 2 else "all"
        await query.answer("Refreshed 🔄" if flt == "refresh" else None)
        if flt == "refresh":
            panel = db.get_user_panel(tg_user.id)
            flt = (panel or {}).get("view_ref") or "all"
        context.user_data.pop("awaiting", None)
        await show_my_bots(update, context, user, flt=flt)
        return

    parts = data.split(":")
    if len(parts) < 3 or parts[0] != "bot":
        await query.answer()
        return

    action = parts[1]
    bot_id = parts[2]
    bot = db.get_bot(bot_id)
    if not _can_manage_bot(bot, tg_user.id, config, db):
        await query.answer("Bot not found or access denied.", show_alert=True)
        return
    assert bot is not None

    if action == "view":
        context.user_data.pop("awaiting", None)
        await query.answer()
        await render_bot_panel(update, context, bot_id)
        return

    if action == "refresh":
        context.user_data.pop("awaiting", None)
        await query.answer("Metrics refreshed 🔄")
        await render_bot_panel(update, context, bot_id)
        return

    if action == "rename":
        await query.answer()
        context.user_data["awaiting"] = {"action": "rename_bot", "bot_id": bot_id}
        await send_or_edit_rich(
            update,
            r_h(f"✏️ {sc('Rename Bot')} — {esc(bot['name'])}", small_caps=False)
            + r_hr()
            + r_table(
                [
                    [f"<b>{sc('Current')}</b>", f"<b>{esc(bot['name'])}</b>"],
                    [f"<b>{sc('ID')}</b>", f"<code>{esc(bot_id)}</code>"],
                ],
                headers=["Field", "Value"],
            )
            + r_aside(sc_text("Send a new display name (1–40 chars). Running bot stays live with zero downtime!"))
            + back_row(f"bot:cfg:{bot_id}", "⬅️ Cancel"),
            view_name="bot",
            view_ref=bot_id,
        )
        return

    if action == "cfg":
        context.user_data.pop("awaiting", None)
        await query.answer()
        await send_or_edit_rich(update, build_bot_config_card(bot))
        return

    if action == "start":
        await query.answer("Starting…")
        ok, msg = await pm.start_bot(bot_id)
        db.log_audit(tg_user.id, "bot_start", bot_id, "ok" if ok else msg[:120])
        notice = f"🟢 Started · {esc(msg)}" if ok else f"💥 Start failed: {esc(clip(msg, 240))}"
        await render_bot_panel(update, context, bot_id, notice=notice)
        return

    if action == "stop":
        await query.answer("Stopping…")
        await pm.stop_bot(bot_id)
        db.log_audit(tg_user.id, "bot_stop", bot_id)
        await render_bot_panel(update, context, bot_id, notice="🔴 Stopped cleanly.")
        return

    if action == "restart":
        await query.answer("Restarting…")
        ok, msg = await pm.restart_bot(bot_id)
        db.log_audit(tg_user.id, "bot_restart", bot_id, "ok" if ok else msg[:120])
        notice = f"🔄 Restarted · {esc(msg)}" if ok else f"💥 Restart failed: {esc(clip(msg, 240))}"
        await render_bot_panel(update, context, bot_id, notice=notice)
        return

    if action == "ar":
        new_val = 0 if bot.get("auto_restart") else 1
        updated = db.update_bot(bot_id, auto_restart=new_val) or bot
        await query.answer(f"Auto-Restart {'ON' if new_val else 'OFF'}")
        await send_or_edit_rich(update, build_bot_config_card(updated))
        return

    if action == "logs":
        await query.answer()
        log_text = pm.read_log_tail(bot, lines=60)
        await send_or_edit_rich(update, build_logs_card(bot, log_text, 60))
        return

    if action == "logclr":
        pm.clear_log(bot)
        await query.answer("Logs cleared")
        log_text = pm.read_log_tail(bot, lines=60)
        await send_or_edit_rich(update, build_logs_card(bot, log_text, 60))
        return

    if action == "logdl":
        log_path = pm.get_log_path(bot)
        if not log_path.exists() or log_path.stat().st_size == 0:
            await query.answer("Log file is empty.", show_alert=True)
            return
        await query.answer("Sending .log…")
        if update.effective_message:
            with open(log_path, "rb") as fh:
                await update.effective_message.reply_document(
                    document=fh,
                    filename=f"{bot['name']}_{bot_id}.log",
                    caption=f"📜 Logs for <b>{esc(bot['name'])}</b> (<code>{bot_id}</code>)",
                    parse_mode=ParseMode.HTML,
                )
        return

    if action == "env":
        context.user_data.pop("awaiting", None)
        reveal = len(parts) > 3 and parts[3] == "1"
        await query.answer()
        await send_or_edit_rich(update, build_env_card(bot, db.get_bot_env(bot_id), reveal=reveal))
        return

    if action == "envadd":
        await query.answer()
        context.user_data["awaiting"] = {"action": "add_env", "bot_id": bot_id}
        await send_or_edit_rich(
            update,
            r_h(f"➕ {sc('Set Env')} — {esc(bot['name'])}", small_caps=False)
            + r_hr()
            + r_code("BOT_TOKEN=123456:ABC...\nDEBUG=false", "env")
            + r_aside(sc_text("Send one or more KEY=VALUE lines. Your message is auto-deleted for security."))
            + back_row(f"bot:env:{bot_id}:0", "⬅️ Cancel"),
        )
        return

    if action == "envdel":
        env_vars = db.get_bot_env(bot_id)
        if not env_vars:
            await query.answer("No vars to delete.", show_alert=True)
            return
        keys = list(env_vars.keys())
        context.user_data[f"envkeys_{bot_id}"] = keys
        await query.answer()
        btn_rows = [[r_btn(f"❌ {k}", callback_data=f"bot:envrm:{bot_id}:{i}", style="danger", small_caps=False)] for i, k in enumerate(keys[:20])]
        btn_rows.append([r_btn("🔥 Clear All", callback_data=f"bot:envclr:{bot_id}", style="danger"), r_btn("⬅️ Back", callback_data=f"bot:env:{bot_id}:0", style="link")])
        await send_or_edit_rich(update, r_h(f"🗑 {sc('Delete Env')} — {esc(bot['name'])}", small_caps=False) + r_hr() + r_btn_rows(btn_rows))
        return

    if action == "envrm":
        idx = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else -1
        keys = context.user_data.get(f"envkeys_{bot_id}") or list(db.get_bot_env(bot_id).keys())
        if 0 <= idx < len(keys):
            db.delete_bot_env_var(bot_id, keys[idx])
            await query.answer(f"Removed {keys[idx]}")
        else:
            await query.answer("Key not found.", show_alert=True)
        await send_or_edit_rich(update, build_env_card(bot, db.get_bot_env(bot_id), reveal=False))
        return

    if action == "envclr":
        removed = db.clear_bot_env(bot_id)
        await query.answer(f"Cleared {removed} var(s)")
        await send_or_edit_rich(update, build_env_card(bot, {}, reveal=False))
        return

    if action == "entry":
        candidates = list_entrypoints(pm.get_app_dir(bot))
        if not candidates:
            await query.answer("No .py or .js files found.", show_alert=True)
            return
        context.user_data[f"ep_{bot_id}"] = candidates
        await query.answer()
        trows = [[f"<code>{esc(rel)}</code>", f"✅ {sc('Active')}" if rel == bot["entrypoint"] else ""] for rel in candidates[:15]]
        btn_rows = [
            [r_btn(f"{'✅ ' if rel == bot['entrypoint'] else ''}{rel if len(rel) <= 28 else '…' + rel[-27:]}", callback_data=f"bot:setep:{bot_id}:{idx}", style="success" if rel == bot["entrypoint"] else None, small_caps=False)]
            for idx, rel in enumerate(candidates[:15])
        ]
        btn_rows.append([r_btn("⬅️ Back", callback_data=f"bot:cfg:{bot_id}", style="link")])
        await send_or_edit_rich(
            update,
            r_h(f"📄 {sc('Entrypoint')} — {esc(bot['name'])}", small_caps=False) + r_hr() + r_table(trows, headers=["File", "State"]) + r_btn_rows(btn_rows),
        )
        return

    if action == "setep":
        idx = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else -1
        candidates = context.user_data.get(f"ep_{bot_id}") or list_entrypoints(pm.get_app_dir(bot))
        if not (0 <= idx < len(candidates)):
            await query.answer("Invalid selection.", show_alert=True)
            return
        chosen = candidates[idx]
        new_runtime = "node" if Path(chosen).suffix.lower() in {".js", ".mjs", ".cjs"} else "python"
        if new_runtime == "node" and not config.node_executable:
            await query.answer("Node.js not installed.", show_alert=True)
            return
        db.update_bot(bot_id, entrypoint=chosen, runtime=new_runtime)
        await query.answer(f"Set to {chosen}")
        await render_bot_panel(update, context, bot_id, notice=f"📄 {sc('Entrypoint set to')} <code>{esc(chosen)}</code> ({runtime_badge(new_runtime)})")
        return

    if action == "deps":
        await query.answer("Scanning & installing…")
        await send_or_edit_rich(
            update,
            r_h(f"📦 {sc('Installing')} — {esc(bot['name'])}", small_caps=False) + r_hr() + r_aside(sc_text("Installing manifest / auto-detected dependencies…")),
        )
        ok, msg = await pm.install_dependencies(bot_id)
        db.log_audit(tg_user.id, "bot_reinstall_deps", bot_id, "ok" if ok else "failed")
        notice = f"✅ {esc(msg)}" if ok else f"⚠️ {sc('Install failed')}: {esc(clip(msg, 240))}"
        await render_bot_panel(update, context, bot_id, notice=notice)
        return

    if action == "pkg":
        await query.answer()
        context.user_data["awaiting"] = {"action": "install_pkg", "bot_id": bot_id}
        tool = "pip" if bot["runtime"] == "python" else "npm"
        sample = "requests pyTelegramBotAPI" if bot["runtime"] == "python" else "axios telegraf"
        await send_or_edit_rich(
            update,
            r_h(f"📥 {sc(f'Install {tool.upper()} Package')} — {esc(bot['name'])}", small_caps=False)
            + r_hr()
            + r_aside(sc_text(f"Send one or more package names separated by spaces (e.g. <code>{sample}</code>)."))
            + back_row(f"bot:cfg:{bot_id}", "⬅️ Cancel"),
        )
        return

    if action == "update":
        await query.answer()
        context.user_data["awaiting"] = {"action": "update_bot_files", "bot_id": bot_id}
        await send_or_edit_rich(
            update,
            r_h(f"♻️ {sc('Update Files')} — {esc(bot['name'])}", small_caps=False)
            + r_hr()
            + r_aside(sc_text("Send the new <code>.py</code>, <code>.js</code>, or <code>.zip</code> file. Env Vars and Bot ID stay safe!"))
            + back_row(f"bot:cfg:{bot_id}", "⬅️ Cancel"),
        )
        return

    if action == "delask":
        await query.answer()
        await send_or_edit_rich(update, build_confirm_delete_card(bot))
        return

    if action == "delok":
        await query.answer("Deleting…")
        ok, msg = await pm.delete_bot(bot_id)
        db.log_audit(tg_user.id, "bot_deleted", bot_id, bot["name"])
        if ok:
            await send_or_edit_rich(
                update,
                r_h("🗑 Bot Deleted") + r_hr() + r_aside(esc(msg)) + back_row("nav:mybots", "🤖 My Bots"),
            )
        else:
            await render_bot_panel(update, context, bot_id, notice=f"⚠️ {esc(msg)}")
        return


async def handle_bot_text_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Handle pending rename, env-var, or package-install text input. Returns True if consumed."""
    state = context.user_data.get("awaiting")
    if not isinstance(state, dict) or state.get("action") not in {"add_env", "install_pkg", "rename_bot"}:
        return False
    msg = update.effective_message
    tg_user = update.effective_user
    if not msg or not tg_user or not msg.text:
        return False

    config, db, pm = get_deps(context)
    action = state["action"]
    bot_id = str(state.get("bot_id", ""))
    bot = db.get_bot(bot_id)
    context.user_data.pop("awaiting", None)
    if not _can_manage_bot(bot, tg_user.id, config, db):
        await send_rich(context.bot, int(msg.chat_id), r_h("⚠️ Access Denied") + r_hr() + r_aside(sc("Bot not found.")))
        return True
    assert bot is not None

    if action == "rename_bot":
        raw_name = " ".join(msg.text.replace("\r", " ").replace("\n", " ").split())
        new_name = "".join(ch for ch in raw_name if ch.isprintable()).strip()
        if not (1 <= len(new_name) <= 40):
            await send_or_edit_rich(
                update,
                r_h("⚠️ Invalid Name")
                + r_hr()
                + r_aside(sc_text("Name must be 1–40 printable characters."))
                + back_row(f"bot:rename:{bot_id}", "✏️ Try Again"),
                view_name="bot",
                view_ref=bot_id,
                cleanup_trigger=True,
            )
            return True
        old_name = bot["name"]
        refreshed = db.update_bot(bot_id, name=new_name) or bot
        db.log_audit(tg_user.id, "bot_renamed", bot_id, f"{old_name} -> {new_name}")
        admin_view = int(refreshed["user_id"]) != tg_user.id
        card = build_bot_detail_card(
            refreshed,
            metrics=pm.get_bot_metrics(refreshed),
            env_count=len(db.get_bot_env(bot_id)),
            show_owner=admin_view,
            is_admin_view=admin_view,
            notice=f"✅ {sc('Renamed to')} <b>{esc(new_name)}</b>",
        )
        await send_or_edit_rich(update, card, view_name="bot", view_ref=bot_id, cleanup_trigger=True)
        return True

    if action == "install_pkg":
        await send_or_edit_rich(
            update,
            r_h(f"📥 {sc('Installing')} — {esc(bot['name'])}", small_caps=False) + r_hr() + r_aside(f"{sc('Installing')} <code>{esc(clip(msg.text.strip(), 80))}</code>…"),
            view_name="bot",
            view_ref=bot_id,
            cleanup_trigger=True,
        )
        ok, pkg_msg = await pm.install_packages(bot_id, msg.text.strip())
        db.log_audit(tg_user.id, "bot_pkg_install", bot_id, msg.text.strip()[:120])
        notice = f"✅ {esc(pkg_msg)}" if ok else f"⚠️ {esc(clip(pkg_msg, 240))}"
        refreshed = db.get_bot(bot_id) or bot
        card = build_bot_detail_card(
            refreshed,
            metrics=pm.get_bot_metrics(refreshed),
            env_count=len(db.get_bot_env(bot_id)),
            notice=notice,
        )
        await send_or_edit_rich(update, card, view_name="bot", view_ref=bot_id)
        return True

    pairs, errors = parse_env_text(msg.text)
    if not pairs:
        err_text = " · ".join(errors[:3]) or "No valid KEY=VALUE pairs found."
        await send_rich(
            context.bot,
            int(msg.chat_id),
            r_h("⚠️ Nothing Saved") + r_hr() + r_aside(esc(err_text)) + back_row(f"bot:env:{bot_id}:0", "⬅️ Env Vars"),
        )
        return True

    db.set_bot_env_bulk(bot_id, pairs)
    db.log_audit(tg_user.id, "bot_env_updated", bot_id, f"keys={','.join(pairs.keys())[:200]}")

    deleted_note = ""
    try:
        await msg.delete()
        deleted_note = f" {sc('Secret message deleted.')}"
    except TelegramError:
        pass

    err_note = f" {sc(f'Skipped {len(errors)} bad line(s).')}" if errors else ""
    notice = f"✅ {sc(f'Saved {len(pairs)} var(s).')}{deleted_note}{err_note}"
    await send_rich(context.bot, int(msg.chat_id), build_env_card(bot, db.get_bot_env(bot_id), reveal=False, notice=notice))
    return True
