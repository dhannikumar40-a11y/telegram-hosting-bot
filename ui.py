"""Bot API 10.3 Rich Message engine, native tables, styled ReplyKeyboardMarkup, and minimal controls."""

from __future__ import annotations

import html
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from telegram import (
    Bot,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    Update,
)
from telegram.constants import ParseMode
from telegram.error import BadRequest, TelegramError

logger = logging.getLogger(__name__)

# ── Branding & Clock ────────────────────────────────────────────────────────────

BRAND_NAME = "D K HOSTING"
BRAND_TAG = "ᴅ ᴋ ʜᴏsᴛɪɴɢ"
IST_TZ = timezone(timedelta(hours=5, minutes=30))


def format_ist_now() -> str:
    return datetime.now(IST_TZ).strftime("%H:%M:%S IST")


# ── Small Caps Typography ───────────────────────────────────────────────────────

_SC_MAP = str.maketrans(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ",
    "ᴀʙᴄᴅᴇꜰɢʜɪᴊᴋʟᴍɴᴏᴘǫʀsᴛᴜᴠᴡxʏᴢᴀʙᴄᴅᴇꜰɢʜɪᴊᴋʟᴍɴᴏᴘǫʀsᴛᴜᴠᴡxʏᴢ",
)
_PROTECTED_TOKEN_RE = re.compile(
    r"(<[^>]+>|&[A-Za-z0-9#]+;|https?://\S+|@[A-Za-z0-9_]+|/[A-Za-z0-9_]+|\.[a-z]{2,4}\b)"
)


def sc(value: Any) -> str:
    """Convert plain text to sleek Unicode small caps."""
    return ("" if value is None else str(value)).translate(_SC_MAP)


def sc_text(value: Any) -> str:
    """Apply small caps while preserving HTML tags, entities, /commands, @mentions, URLs, and file extensions."""
    text = "" if value is None else str(value)
    parts = _PROTECTED_TOKEN_RE.split(text)
    out: list[str] = []
    for idx, part in enumerate(parts):
        if idx % 2 == 1:
            out.append(part)
        else:
            out.append(part.translate(_SC_MAP))
    return "".join(out)


# ── Persistent Reply Keyboard Labels ────────────────────────────────────────────

BTN_DEPLOY = "📤 ᴅᴇᴘʟᴏʏ"
BTN_MY_BOTS = "🤖 ᴍʏ ʙᴏᴛs"
BTN_STATUS = "📊 sᴛᴀᴛᴜs"
BTN_ADMIN = "🛡 ᴀᴅᴍɪɴ ᴘᴀɴᴇʟ"
BTN_REQUEST = "📨 ʀᴇǫᴜᴇsᴛ ᴀᴄᴄᴇss"
BTN_CHECK_STATUS = "🔄 ᴄʜᴇᴄᴋ sᴛᴀᴛᴜs"

# Keep legacy plain-text aliases so older cached keyboards continue working smoothly.
DEPLOY_LABELS = {BTN_DEPLOY, "📤 Deploy"}
MY_BOTS_LABELS = {BTN_MY_BOTS, "🤖 My Bots"}
STATUS_LABELS = {BTN_STATUS, "📊 Status"}
ADMIN_LABELS = {BTN_ADMIN, "🛡 Admin Panel", "🛡 Admin"}
REQUEST_LABELS = {BTN_REQUEST, BTN_CHECK_STATUS, "📨 Request Access", "🔄 Check Status"}

REPLY_NAV_LABELS = DEPLOY_LABELS | MY_BOTS_LABELS | STATUS_LABELS | ADMIN_LABELS | REQUEST_LABELS

STATUS_BADGES = {
    "running": "🟢 ʀᴜɴɴɪɴɢ",
    "stopped": "🔴 sᴛᴏᴘᴘᴇᴅ",
    "installing": "⏳ ɪɴsᴛᴀʟʟɪɴɢ",
    "crashed": "💥 ᴄʀᴀsʜᴇᴅ",
    "error": "⚠️ ᴇʀʀᴏʀ",
}

USER_STATUS_BADGES = {
    "new": "⚪ ɴᴏᴛ ʀᴇǫᴜᴇsᴛᴇᴅ",
    "pending": "🟡 ᴘᴇɴᴅɪɴɢ",
    "approved": "✅ ᴀᴘᴘʀᴏᴠᴇᴅ",
    "rejected": "❌ ʀᴇᴊᴇᴄᴛᴇᴅ",
    "banned": "🚫 ʙᴀɴɴᴇᴅ",
}

# ── Escaping & Formatting Helpers ───────────────────────────────────────────────


def esc(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def clip(text: str, limit: int = 3200, *, keep_tail: bool = False) -> str:
    if len(text) <= limit:
        return text
    if keep_tail:
        return "…(truncated)…\n" + text[-(limit - 18) :]
    return text[: limit - 1] + "…"


def progress_bar(percent: float, width: int = 8) -> str:
    clamped = max(0.0, min(100.0, float(percent)))
    filled = round((clamped / 100.0) * width)
    return f"{'▰' * filled}{'▱' * (width - filled)} {clamped:.0f}%"


def format_bytes(num_bytes: float) -> str:
    units = ("B", "KB", "MB", "GB", "TB")
    size = float(max(0.0, num_bytes))
    for unit in units:
        if size < 1024.0 or unit == units[-1]:
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024.0
    return f"{size:.1f} TB"


def format_uptime(started_at: str | None) -> str:
    if not started_at:
        return "—"
    try:
        dt = datetime.strptime(started_at, "%Y-%m-%d %H:%M:%S UTC").replace(tzinfo=timezone.utc)
    except ValueError:
        return esc(started_at)
    delta = max(0, int((datetime.now(timezone.utc) - dt).total_seconds()))
    days, rem = divmod(delta, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, seconds = divmod(rem, 60)
    parts: list[str] = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if minutes:
        parts.append(f"{minutes}m")
    if not parts or (not days and not hours):
        parts.append(f"{seconds}s")
    return " ".join(parts)


def format_seconds(seconds: float) -> str:
    total = max(0, int(seconds))
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m {secs}s"
    return f"{secs}s"


def user_display_link(user_id: int, first_name: str = "", username: str = "") -> str:
    label = (first_name or username or str(user_id)).strip()
    mention = f'<a href="tg://user?id={user_id}">{esc(label)}</a>'
    if username:
        return f"{mention} (@{esc(username.lstrip('@'))})"
    return mention


def mask_secret(value: str) -> str:
    if len(value) <= 4:
        return "•" * max(4, len(value))
    return f"{value[:2]}{'•' * min(8, len(value) - 4)}{value[-2:]}"


def runtime_badge(runtime: str) -> str:
    return "🐍 ᴘʏᴛʜᴏɴ" if runtime == "python" else "🟨 ɴᴏᴅᴇ.ᴊs"


def status_badge(status: str) -> str:
    return STATUS_BADGES.get(status, f"❔ {sc(status)}")


def user_status_badge(status: str, is_admin: bool = False) -> str:
    if is_admin:
        return "👑 ᴀᴅᴍɪɴ"
    return USER_STATUS_BADGES.get(status, f"❔ {sc(status)}")


# ── Rich HTML Block Primitives (Bot API 10.1–10.3) ──────────────────────────────

def r_h(text: str, level: int = 3, *, small_caps: bool = True) -> str:
    lvl = max(1, min(6, level))
    body = sc_text(text) if small_caps else text
    return f"<h{lvl}>{body}</h{lvl}>"


def r_p(text: str) -> str:
    return f"<p>{text}</p>"


def r_hr() -> str:
    return "<hr/>"


def r_aside(text: str) -> str:
    return f"<aside>{text}</aside>"


def r_quote(text: str, *, expandable: bool = False) -> str:
    attr = " expandable" if expandable else ""
    return f"<blockquote{attr}>{text}</blockquote>"


def r_details(summary: str, inner_html: str, *, open_: bool = False, small_caps: bool = True) -> str:
    attr = " open" if open_ else ""
    label = sc_text(esc(summary)) if small_caps else esc(summary)
    return f"<details{attr}><summary>{label}</summary>{inner_html}</details>"


def r_code(text: str, lang: str = "") -> str:
    safe = esc(text)
    if lang:
        return f'<pre><code class="language-{esc(lang)}">{safe}</code></pre>'
    return f"<pre>{safe}</pre>"


def r_footer(text: str, *, small_caps: bool = True) -> str:
    body = sc_text(text) if small_caps else text
    return f"<footer>{body}</footer>"


def r_table(
    rows: list[list[str]],
    *,
    headers: list[str] | None = None,
    caption: str | None = None,
    aligns: list[str] | None = None,
    bordered: bool = True,
    striped: bool = True,
    compact: bool = True,
    small_caps_headers: bool = True,
    small_caps_caption: bool = True,
) -> str:
    """Build a native Telegram RichBlockTable. Cells contain pre-escaped inline HTML only."""
    attrs: list[str] = []
    if bordered:
        attrs.append("bordered")
    if striped:
        attrs.append("striped")
    if compact:
        attrs.append("compact")
    attr_str = f" {' '.join(attrs)}" if attrs else ""
    parts = [f"<table{attr_str}>"]
    if caption:
        cap = sc_text(esc(caption)) if small_caps_caption else esc(caption)
        parts.append(f"<caption>{cap}</caption>")
    if headers:
        cells = []
        for idx, h in enumerate(headers):
            al = aligns[idx] if aligns and idx < len(aligns) else ""
            al_attr = f' align="{al}"' if al in {"left", "center", "right"} else ""
            hdr = sc_text(h) if small_caps_headers else h
            cells.append(f"<th{al_attr}>{hdr}</th>")
        parts.append(f"<tr>{''.join(cells)}</tr>")
    for row in rows:
        cells = []
        for idx, cell in enumerate(row):
            al = aligns[idx] if aligns and idx < len(aligns) else ""
            al_attr = f' align="{al}"' if al in {"left", "center", "right"} else ""
            cells.append(f"<td{al_attr}>{cell}</td>")
        parts.append(f"<tr>{''.join(cells)}</tr>")
    parts.append("</table>")
    return "".join(parts)


def r_btn(
    text: str,
    *,
    callback_data: str | None = None,
    url: str | None = None,
    style: str | None = None,
    small_caps: bool = True,
) -> str:
    """Build a <tg-button> for use inside <tg-button-row> (never inside tables/details)."""
    if bool(callback_data) == bool(url):
        raise ValueError("Provide exactly one of callback_data or url")
    valid_style = style if style in {"primary", "success", "danger", "link"} else None
    if url and valid_style == "link":
        # Bot API rule: style="link" is only valid on callback_data buttons.
        valid_style = None
    attrs: list[str] = []
    if url:
        attrs.append('type="url"')
        attrs.append(f'url="{esc(url)}"')
    else:
        assert callback_data is not None
        if len(callback_data.encode("utf-8")) > 64:
            raise ValueError(f"callback_data exceeds 64 bytes: {callback_data!r}")
        attrs.append('type="callback_data"')
        attrs.append(f'data="{esc(callback_data)}"')
    if valid_style:
        attrs.append(f'style="{valid_style}"')
    label = sc_text(esc(text)) if small_caps else esc(text)
    return f"<tg-button {' '.join(attrs)}>{label}</tg-button>"


def r_btn_rows(rows: list[list[str]], *, align: str = "center") -> str:
    """Wrap rows of <tg-button> elements in <tg-button-row> blocks (1..8 buttons per row)."""
    out: list[str] = []
    al = align if align in {"left", "center", "right"} else "center"
    for row in rows:
        clean = [b for b in row if b]
        if not clean:
            continue
        out.append(f'<tg-button-row align="{al}">{"".join(clean[:8])}</tg-button-row>')
    return "".join(out)


def back_row(callback_data: str = "nav:home", label: str = "⬅️ Back") -> str:
    return r_btn_rows([[r_btn(label, callback_data=callback_data, style="link")]])


# ── Legacy HTML Fallback Converter ──────────────────────────────────────────────

_BTN_ROW_RE = re.compile(r"<tg-button-row[^>]*>(.*?)</tg-button-row>", re.DOTALL)
_BTN_RE = re.compile(r"<tg-button\s+([^>]*)>(.*?)</tg-button>", re.DOTALL)
_ATTR_RE = re.compile(r'(\w+)="([^"]*)"')


def extract_fallback_markup(rich_html: str) -> InlineKeyboardMarkup | None:
    """Extract <tg-button-row> buttons into a styled InlineKeyboardMarkup for legacy sendMessage fallback."""
    rows: list[list[InlineKeyboardButton]] = []
    for row_match in _BTN_ROW_RE.finditer(rich_html):
        kb_row: list[InlineKeyboardButton] = []
        for btn_match in _BTN_RE.finditer(row_match.group(1)):
            attrs = dict(_ATTR_RE.findall(btn_match.group(1)))
            label = html.unescape(btn_match.group(2))
            style = attrs.get("style")
            if style == "link":
                style = None
            if attrs.get("type") == "url" and attrs.get("url"):
                kb_row.append(InlineKeyboardButton(label, url=html.unescape(attrs["url"]), style=style))
            elif attrs.get("data"):
                kb_row.append(InlineKeyboardButton(label, callback_data=html.unescape(attrs["data"]), style=style))
        if kb_row:
            rows.append(kb_row)
    return InlineKeyboardMarkup(rows) if rows else None


def rich_to_fallback_html(rich_html: str) -> str:
    """Convert Rich HTML into clean legacy sendMessage(parse_mode=HTML) text if ever needed."""
    text = _BTN_ROW_RE.sub("", rich_html)
    text = re.sub(r"<h[1-6]>(.*?)</h[1-6]>", r"<b>\1</b>\n", text, flags=re.DOTALL)
    text = re.sub(r"<hr\s*/?>", "\n━━━━━━━━━━━━━━━━━━━━━━\n", text)
    text = re.sub(r"<caption>(.*?)</caption>", r"<b>\1</b>\n", text, flags=re.DOTALL)
    text = re.sub(r"<t[hd][^>]*>(.*?)</t[hd]>", r"\1  ", text, flags=re.DOTALL)
    text = re.sub(r"</tr>", "\n", text)
    text = re.sub(r"</?(table|tr|details|p|aside|footer)[^>]*>", "\n", text)
    text = re.sub(r"<summary>(.*?)</summary>", r"\n<b>▸ \1</b>\n", text, flags=re.DOTALL)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return clip(text, 4000)


# ── Styled Persistent Reply Keyboards (Bot API 9.4+) ────────────────────────────

def main_reply_kb(*, is_admin: bool, pending_count: int = 0) -> ReplyKeyboardMarkup:
    """Clean persistent bottom ReplyKeyboardMarkup (2 -> 1 -> 1 layout)."""
    rows: list[list[KeyboardButton]] = [
        [
            KeyboardButton(BTN_DEPLOY, style="primary"),
            KeyboardButton(BTN_STATUS),
        ],
        [
            KeyboardButton(BTN_MY_BOTS, style="success"),
        ],
    ]
    if is_admin:
        admin_style = "danger" if pending_count > 0 else "primary"
        rows.append([KeyboardButton(BTN_ADMIN, style=admin_style)])
    return ReplyKeyboardMarkup(
        rows,
        resize_keyboard=True,
        is_persistent=True,
        input_field_placeholder=sc_text("Send .py, .js, or .zip to deploy…"),
    )


def gate_reply_kb(status: str) -> ReplyKeyboardMarkup | ReplyKeyboardRemove:
    if status in {"new", "rejected"}:
        return ReplyKeyboardMarkup(
            [[KeyboardButton(BTN_REQUEST, style="primary")]],
            resize_keyboard=True,
            is_persistent=True,
            input_field_placeholder=sc_text("Request access to unlock hosting…"),
        )
    if status == "pending":
        return ReplyKeyboardMarkup(
            [[KeyboardButton(BTN_CHECK_STATUS, style="primary")]],
            resize_keyboard=True,
            is_persistent=True,
            input_field_placeholder=sc_text("Waiting for admin approval…"),
        )
    return ReplyKeyboardRemove()


# ── Rich Message Transport (sendRichMessage & editMessageText) ──────────────────

async def send_rich(
    bot: Bot,
    chat_id: int,
    rich_html: str,
    *,
    reply_markup: ReplyKeyboardMarkup | InlineKeyboardMarkup | ReplyKeyboardRemove | None = None,
    disable_notification: bool = False,
) -> Message | None:
    """Send a native Bot API 10.3 Rich Message with automatic legacy HTML fallback."""
    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "rich_message": {"html": rich_html, "skip_entity_detection": True},
    }
    if disable_notification:
        payload["disable_notification"] = True
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup.to_dict()

    try:
        res = await bot._post("sendRichMessage", payload)
        return Message.de_json(res, bot)
    except BadRequest as exc:
        logger.warning("sendRichMessage BadRequest (falling back to HTML): %s", exc)
    except TelegramError as exc:
        logger.warning("sendRichMessage failed (falling back to HTML): %s", exc)

    fb_markup = reply_markup if reply_markup is not None else extract_fallback_markup(rich_html)
    try:
        return await bot.send_message(
            chat_id=chat_id,
            text=rich_to_fallback_html(rich_html),
            parse_mode=ParseMode.HTML,
            reply_markup=fb_markup,
            disable_web_page_preview=True,
            disable_notification=disable_notification,
        )
    except TelegramError as exc:
        logger.error("Fallback send_message also failed for chat %s: %s", chat_id, exc)
        return None


async def edit_rich(
    bot: Bot,
    chat_id: int,
    message_id: int,
    rich_html: str,
    *,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> Message | bool | None:
    """Edit an existing message into a native Rich Message in place."""
    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "message_id": message_id,
        "rich_message": {"html": rich_html, "skip_entity_detection": True},
    }
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup.to_dict()
    try:
        res = await bot._post("editMessageText", payload)
        if isinstance(res, dict):
            return Message.de_json(res, bot)
        return bool(res)
    except BadRequest as exc:
        low = str(exc).lower()
        if "message is not modified" in low:
            return True
        logger.debug("edit_rich BadRequest (will fall back): %s", exc)
        return None
    except TelegramError as exc:
        logger.debug("edit_rich TelegramError: %s", exc)
        return None


_panel_db: Any = None


def set_panel_db(db: Any) -> None:
    """Bind the SQLite database used for persistent single-panel message editing."""
    global _panel_db
    _panel_db = db


async def delete_msg_quietly(bot: Bot, chat_id: int, message_id: int) -> None:
    try:
        await bot.delete_message(chat_id=chat_id, message_id=message_id)
    except TelegramError:
        pass


def _save_panel(user_id: int | None, chat_id: int, message_id: int, view_name: str = "", view_ref: str = "") -> None:
    if not _panel_db or not user_id:
        return
    try:
        _panel_db.set_user_panel(int(user_id), int(chat_id), int(message_id), view_name=view_name, view_ref=view_ref)
    except Exception:
        pass


def _load_panel(user_id: int | None) -> dict[str, Any] | None:
    if not _panel_db or not user_id:
        return None
    try:
        return _panel_db.get_user_panel(int(user_id))
    except Exception:
        return None


async def send_or_edit_rich(
    update: Update,
    rich_html: str,
    *,
    reply_markup: ReplyKeyboardMarkup | InlineKeyboardMarkup | ReplyKeyboardRemove | None = None,
    force_new: bool = False,
    view_name: str = "",
    view_ref: str = "",
    cleanup_trigger: bool = False,
) -> Message | bool | None:
    """Rich panel engine: inline callbacks edit in place; Reply Keyboard/commands post fresh at bottom."""
    bot = update.get_bot()
    query = update.callback_query
    tg_user = update.effective_user
    chat = update.effective_chat
    uid = int(tg_user.id) if tg_user else None

    if cleanup_trigger and not query and update.message and chat:
        await delete_msg_quietly(bot, int(chat.id), int(update.message.message_id))

    # 1) Callback button taps edit their own message directly.
    if query and not force_new and query.message:
        edit_markup = reply_markup if isinstance(reply_markup, InlineKeyboardMarkup) else None
        msg_chat = int(query.message.chat_id)
        msg_id = int(query.message.message_id)
        edited = await edit_rich(bot, msg_chat, msg_id, rich_html, reply_markup=edit_markup)
        if edited is not None:
            _save_panel(uid, msg_chat, msg_id, view_name=view_name, view_ref=view_ref)
            return edited

    if not chat:
        return None
    chat_id = int(chat.id)

    # 2) Reply Keyboard taps, commands, and text inputs always post a fresh panel at the
    #    bottom of the chat (never editing an old message higher up), then quietly remove
    #    the previous panel so chat stays clean with no flash.
    saved = _load_panel(uid)
    sent = await send_rich(bot, chat_id, rich_html, reply_markup=reply_markup)
    if sent is not None:
        if saved and int(saved["chat_id"]) == chat_id and int(saved["message_id"]) != int(sent.message_id):
            await delete_msg_quietly(bot, chat_id, int(saved["message_id"]))
        _save_panel(uid, int(sent.chat_id), int(sent.message_id), view_name=view_name, view_ref=view_ref)
    return sent


# ── Rich Screen Builders (Clean, Native Tables, Zero Bloat) ─────────────────────

def build_welcome_card(
    user: dict[str, Any],
    bots: list[dict[str, Any]],
    *,
    max_upload_mb: int,
    is_admin: bool,
    pending_count: int = 0,
) -> str:
    running = sum(1 for b in bots if b["status"] == "running")
    slots_text = "∞" if is_admin else f"{len(bots)}/{user['max_slots']}"
    role = "👑 ᴀᴅᴍɪɴ" if is_admin else "✅ ᴀᴘᴘʀᴏᴠᴇᴅ"

    rows = [
        [f"<b>{sc('Account')}</b>", f"{esc(user.get('first_name') or 'User')} · {role}"],
        [f"<b>{sc('User ID')}</b>", f"<code>{user['user_id']}</code>"],
        [f"<b>{sc('Bots')}</b>", f"🟢 <b>{running}</b> {sc('running')} · <b>{len(bots)}</b> {sc('total')}"],
        [f"<b>{sc('Slots')}</b>", f"<code>{slots_text}</code> · {sc('max')} <code>{max_upload_mb} MB</code>"],
    ]

    guide = r_table(
        [
            ["🐍 ᴘʏᴛʜᴏɴ", "<code>.py</code> / <code>.zip</code>", f"{sc('Auto')} <code>venv</code> + <code>requirements.txt</code>"],
            ["🟨 ɴᴏᴅᴇ.ᴊs", "<code>.js</code> / <code>.zip</code>", f"{sc('Auto')} <code>npm install</code>"],
        ],
        headers=["Runtime", "Format", "Setup"],
    )

    alert = ""
    btn_rows: list[list[str]] = [
        [
            r_btn("📤 Upload File", callback_data="nav:upload", style="primary"),
            r_btn("🤖 My Bots", callback_data="nav:mybots", style="success"),
        ]
    ]
    if is_admin:
        if pending_count > 0:
            alert = r_aside(f"🔔 <b>{pending_count} {sc('pending request(s)')}</b> {sc('waiting for approval.')}")
        btn_rows.append(
            [
                r_btn(
                    f"🛡 Admin Panel ({pending_count})" if pending_count > 0 else "🛡 Admin Panel",
                    callback_data="adm:home",
                    style="danger" if pending_count > 0 else "primary",
                )
            ]
        )

    return (
        r_h(f"⚡ {BRAND_TAG}", small_caps=False)
        + r_hr()
        + r_p(f"<i>{sc('Cloud Bot Platform')} · 🐍 ᴘʏᴛʜᴏɴ 3 &amp; 🟨 ɴᴏᴅᴇ.ᴊs</i>")
        + alert
        + r_table(rows, headers=["Field", "Value"], caption="Dashboard")
        + r_details("Supported Runtimes & Tips", guide + r_p(sc_text("Send a <code>.py</code>, <code>.js</code>, or <code>.zip</code> file anytime — no menu needed!")))
        + r_btn_rows(btn_rows)
        + r_footer(f"{BRAND_TAG} • /help {sc('for commands')} • {format_ist_now()}", small_caps=False)
    )


def build_access_gate_card(
    user: dict[str, Any],
    latest_request: dict[str, Any] | None = None,
    support_contact: str = "",
) -> str:
    status = user.get("status", "new")
    badge = user_status_badge(status, bool(user.get("is_admin")))
    name_line = user_display_link(int(user["user_id"]), user.get("first_name", ""), user.get("username", ""))

    titles = {
        "pending": "⏳ Request Pending",
        "rejected": "❌ Access Declined",
        "banned": "🚫 Account Restricted",
    }
    header = titles.get(status, "🔐 Authorization Required")
    rows = [
        [f"<b>{sc('User')}</b>", name_line],
        [f"<b>{sc('ID')}</b>", f"<code>{user['user_id']}</code>"],
        [f"<b>{sc('Status')}</b>", badge],
    ]
    if latest_request and status in {"pending", "rejected"}:
        rows.append([f"<b>{sc('Request')}</b>", f"<code>#{latest_request['id']}</code> · {esc(latest_request.get('created_at', ''))}"])

    if status == "pending":
        callout = r_aside(sc_text("Your request is with the admins. You'll get a notification as soon as it's approved."))
        btns = r_btn_rows([[r_btn("🔄 Refresh Status", callback_data="req:refresh", style="primary")]])
    elif status == "rejected":
        callout = r_aside(sc_text("Your previous request was declined. You can request again with a short note."))
        btns = r_btn_rows(
            [[
                r_btn("📨 Request Again", callback_data="req:quick", style="primary"),
                r_btn("✍️ With Note", callback_data="req:note"),
            ]]
        )
    elif status == "banned":
        reason = user.get("ban_reason") or "Access revoked by administrator."
        callout = r_aside(f"{sc('Reason')}: {esc(clip(reason, 200))}")
        btns = ""
    else:
        callout = r_aside(sc_text("Request access below to unlock Python & Node.js bot hosting."))
        btns = r_btn_rows(
            [[
                r_btn("📨 Request Access", callback_data="req:quick", style="primary"),
                r_btn("✍️ Add Note", callback_data="req:note"),
            ]]
        )

    footer_text = f"{BRAND_TAG} • {sc('Support')}: {esc(support_contact)}" if support_contact else f"{BRAND_TAG} • {sc('Private Cloud Hosting')}"
    return r_h(header) + r_hr() + r_table(rows, headers=["Field", "Details"]) + callout + btns + r_footer(footer_text, small_caps=False)


def build_admin_request_card(
    req: dict[str, Any],
    *,
    default_slots: int = 2,
    decision_note: str = "",
    include_actions: bool = True,
    queue_label: str = "",
    nav_row: list[str] | None = None,
) -> str:
    user_link = user_display_link(int(req["user_id"]), req.get("first_name", ""), req.get("username", ""))
    req_status = req.get("status", "pending")
    badge = {
        "pending": "🟡 ᴘᴇɴᴅɪɴɢ",
        "approved": "✅ ᴀᴘᴘʀᴏᴠᴇᴅ",
        "rejected": "❌ ʀᴇᴊᴇᴄᴛᴇᴅ",
        "banned": "🚫 ʙᴀɴɴᴇᴅ",
    }.get(req_status, esc(req_status))
    reason = req.get("reason") or "No note provided."

    rows = [
        [f"<b>{sc('Request')}</b>", f"<code>#{req['id']}</code>"],
        [f"<b>{sc('User')}</b>", user_link],
        [f"<b>{sc('ID')}</b>", f"<code>{req['user_id']}</code>"],
        [f"<b>{sc('Status')}</b>", badge],
        [f"<b>{sc('Time')}</b>", f"<code>{esc(req.get('created_at', ''))}</code>"],
    ]
    sub = r_footer(esc(queue_label)) if queue_label else ""
    note_block = r_aside(f"💬 {esc(clip(reason, 350))}")
    decision_block = r_p(decision_note) if decision_note else ""

    btn_rows: list[list[str]] = []
    if include_actions and req_status == "pending":
        btn_rows.append(
            [
                r_btn("✅ Approve", callback_data=f"reqadm:app:{req['id']}:{default_slots}", style="success"),
                r_btn("❌ Reject", callback_data=f"reqadm:rej:{req['id']}", style="danger"),
            ]
        )
    if nav_row:
        btn_rows.append(nav_row)

    return (
        r_h("📨 Access Request")
        + r_hr()
        + r_table(rows, headers=["Field", "Info"])
        + note_block
        + decision_block
        + r_btn_rows(btn_rows)
        + sub
    )


def build_force_join_card(channel: str, invite_url: str | None) -> str:
    rows = [
        [f"<b>{sc('Channel')}</b>", f"<code>{esc(channel)}</code>"],
        [f"<b>{sc('Status')}</b>", f"🔒 {sc('Join required')}"],
    ]
    row: list[str] = []
    if invite_url:
        row.append(r_btn("📢 Join Channel", url=invite_url, style="primary"))
    row.append(r_btn("🔄 Verify", callback_data="nav:verify_join", style="success"))
    return (
        r_h("📢 Join Channel Required")
        + r_hr()
        + r_table(rows, headers=["Requirement", "Value"])
        + r_p(sc_text("Join our updates channel first, then tap <b>Verify</b>."))
        + r_btn_rows([row])
    )


def build_upload_guide_card(max_upload_mb: int) -> str:
    table = r_table(
        [
            ["🐍 ᴘʏᴛʜᴏɴ", "<code>.py</code>", f"{sc('Auto')} <code>venv</code> + {sc('imports')}"],
            ["🟨 ɴᴏᴅᴇ.ᴊs", "<code>.js</code>", f"{sc('Auto')} <code>npm</code> {sc('packages')}"],
            ["🗜 ᴀʀᴄʜɪᴠᴇ", "<code>.zip</code>", "<code>requirements.txt</code> / <code>package.json</code>"],
        ],
        headers=["Type", "File", "Auto Setup"],
        caption=f"Max upload: {max_upload_mb} MB",
    )
    return (
        r_h("📤 Deploy a Bot")
        + r_hr()
        + table
        + r_aside(sc_text("Send your file directly in this chat — dependencies install automatically!"))
        + back_row("nav:home", "⬅️ Cancel")
        + r_footer(f"{BRAND_TAG} • {sc('Instant Cloud Deploy')}", small_caps=False)
    )


def build_my_bots_card(bots: list[dict[str, Any]], *, slots_text: str, flt: str = "all") -> str:
    clean_flt = flt if flt in {"all", "live", "crashed"} else "all"
    running = sum(1 for b in bots if b["status"] == "running")
    crashed = sum(1 for b in bots if b["status"] in {"crashed", "error"})
    stopped = len(bots) - running - crashed

    if not bots:
        summary = r_table(
            [[f"<b>{sc('Slots')}</b>", f"<code>{esc(slots_text)}</code>"], [f"<b>{sc('Bots')}</b>", f"0 {sc('deployed')}"]],
        )
        return (
            r_h("🤖 My Bots")
            + r_hr()
            + summary
            + r_aside(sc_text("Send a <code>.py</code>, <code>.js</code>, or <code>.zip</code> file anytime to launch your first bot."))
            + r_btn_rows(
                [[
                    r_btn("📤 Deploy Bot", callback_data="nav:upload", style="primary"),
                    r_btn("🔄 Refresh", callback_data="nav:mybots:refresh"),
                ]]
            )
            + r_footer(f"{BRAND_TAG} • {sc('Synced')} {format_ist_now()}", small_caps=False)
        )

    state_parts = [f"🟢 <b>{running}</b> {sc('live')}"]
    if crashed:
        state_parts.append(f"💥 <b>{crashed}</b> {sc('crashed')}")
    if stopped > 0:
        state_parts.append(f"🔴 <b>{stopped}</b> {sc('off')}")
    summary_bar = r_table(
        [[" · ".join(state_parts), f"📦 <code>{esc(slots_text)}</code>"]],
        headers=["Fleet", "Slots"],
        aligns=["left", "right"],
    )

    if clean_flt == "live":
        visible_bots = [b for b in bots if b["status"] == "running"]
    elif clean_flt == "crashed":
        visible_bots = [b for b in bots if b["status"] in {"crashed", "error"}]
    else:
        visible_bots = bots

    btn_rows: list[list[str]] = [
        [
            r_btn(f"All ({len(bots)})", callback_data="nav:mybots:all", style="primary" if clean_flt == "all" else None),
            r_btn(f"🟢 Live ({running})", callback_data="nav:mybots:live", style="success" if clean_flt == "live" else None),
            r_btn(f"💥 Crashed ({crashed})", callback_data="nav:mybots:crashed", style="danger" if clean_flt == "crashed" else None),
        ]
    ]

    sections: list[str] = []
    pair: list[str] = []
    if not visible_bots:
        empty_msg = (
            "🎉 No crashed bots — everything looks healthy!"
            if clean_flt == "crashed"
            else "⚪ No running bots right now. Tap All to view stopped bots."
        )
        sections.append(r_aside(sc_text(empty_msg)))
    else:
        for bot in visible_bots:
            bid = bot["id"]
            st = bot["status"]
            lang_icon = "🐍" if bot["runtime"] == "python" else "🟨"
            icon = {"running": "🟢", "installing": "⏳", "crashed": "💥", "error": "⚠️"}.get(st, "🔴")
            label = bot["name"] if len(bot["name"]) <= 18 else bot["name"][:17] + "…"

            if st == "running":
                ram = format_bytes(bot.get("_mem_bytes", 0))
                up = format_uptime(bot.get("last_started_at"))
                detail_line = f"💾 <code>{ram}</code> · ⏱ <code>{up}</code>"
                open_style = "success"
            elif st in {"crashed", "error"}:
                err = str(bot.get("_last_error") or "").strip()
                detail_line = f"⚠️ <i>{esc(clip(err, 72))}</i>" if err else f"<i>{sc('Tap bot below to inspect logs.')}</i>"
                open_style = "danger"
            elif st == "installing":
                detail_line = f"<i>{sc('Installing dependencies…')}</i>"
                open_style = "primary"
            else:
                detail_line = f"<i>{sc('Stopped · Ready to launch')}</i>"
                open_style = None

            sections.append(
                r_aside(
                    f"{lang_icon} <b>{esc(bot['name'])}</b>  ·  {icon} <b>{sc(st)}</b><br>"
                    f"<code>{esc(bid)}</code> · <code>{esc(bot['entrypoint'])}</code><br>"
                    f"{detail_line}"
                )
            )
            pair.append(r_btn(f"{icon} {label}", callback_data=f"bot:view:{bid}", style=open_style, small_caps=False))
            if len(pair) == 2:
                btn_rows.append(pair)
                pair = []

    if pair:
        btn_rows.append(pair)
    btn_rows.append(
        [
            r_btn("🔄 Refresh", callback_data="nav:mybots:refresh"),
            r_btn("➕ Deploy New", callback_data="nav:upload", style="primary"),
        ]
    )

    return (
        r_h("🤖 My Bots")
        + r_hr()
        + summary_bar
        + "".join(sections)
        + r_btn_rows(btn_rows)
        + r_footer(f"{BRAND_TAG} • {sc('Synced')} {format_ist_now()}", small_caps=False)
    )


def build_bot_detail_card(
    bot: dict[str, Any],
    *,
    metrics: dict[str, Any],
    env_count: int = 0,
    show_owner: bool = False,
    is_admin_view: bool = False,
    notice: str = "",
) -> str:
    status = bot.get("status", "stopped")
    alive = bool(metrics.get("alive", False))
    cpu = metrics.get("cpu_percent", 0.0)
    mem_bytes = metrics.get("memory_bytes", 0)
    procs = metrics.get("process_count", 0)
    ar_text = f"🟢 {sc('ON')}" if bot.get("auto_restart") else f"🔴 {sc('OFF')}"
    pid_text = f"<code>{bot['pid']}</code> ({procs})" if (alive and bot.get("pid")) else "—"
    uptime = format_uptime(bot.get("last_started_at")) if alive else "—"

    rows: list[list[str]] = []
    if show_owner:
        owner = user_display_link(int(bot["user_id"]), bot.get("owner_name") or "", bot.get("owner_username") or "")
        rows.append([f"<b>{sc('Owner')}</b>", owner])
    rows.extend(
        [
            [f"<b>{sc('Status')}</b>", status_badge(status)],
            [f"<b>{sc('Runtime')}</b>", f"{runtime_badge(bot['runtime'])} · <code>{esc(bot['entrypoint'])}</code>"],
            [f"<b>{sc('PID / Uptime')}</b>", f"{pid_text} · <code>{uptime}</code>"],
            [f"<b>{sc('RAM / CPU')}</b>", f"<code>{format_bytes(mem_bytes)}</code> · <code>{cpu:.1f}%</code>"],
            [f"<b>{sc('Auto-Restart')}</b>", ar_text],
        ]
    )
    if not alive and bot.get("last_exit_code") is not None:
        rows.append([f"<b>{sc('Exit Code')}</b>", f"<code>{bot['last_exit_code']}</code>"])

    bid = bot["id"]
    if alive:
        row1 = [
            r_btn("⏹ Stop", callback_data=f"bot:stop:{bid}", style="danger"),
            r_btn("🔄 Restart", callback_data=f"bot:restart:{bid}", style="primary"),
        ]
    else:
        row1 = [
            r_btn("▶️ Start", callback_data=f"bot:start:{bid}", style="success"),
            r_btn("📦 Deps", callback_data=f"bot:deps:{bid}", style="primary"),
        ]

    row2 = [
        r_btn("📜 Logs", callback_data=f"bot:logs:{bid}"),
        r_btn("⚙️ Config", callback_data=f"bot:cfg:{bid}"),
    ]
    back_cb = "adm:bots:all:0" if is_admin_view else "nav:mybots"
    row3 = [
        r_btn("🔄 Refresh", callback_data=f"bot:refresh:{bid}"),
        r_btn("🗑 Delete", callback_data=f"bot:delask:{bid}", style="danger"),
        r_btn("⬅️ List", callback_data=back_cb, style="link"),
    ]

    banner = r_aside(notice) if notice else ""
    return (
        r_h(f"🤖 {esc(bot['name'])}", small_caps=False)
        + r_hr()
        + banner
        + r_table(rows, headers=["Metric", "Value"], caption=f"ID: {bid}", small_caps_caption=False)
        + r_btn_rows([row1, row2, row3])
        + r_footer(f"{BRAND_TAG} • {sc('Synced')} {format_ist_now()}", small_caps=False)
    )


def build_bot_config_card(bot: dict[str, Any]) -> str:
    bid = bot["id"]
    ar_on = bool(bot.get("auto_restart"))
    rows = [
        [f"<b>{sc('Name')}</b>", f"<b>{esc(bot['name'])}</b>"],
        [f"<b>{sc('Entrypoint')}</b>", f"<code>{esc(bot['entrypoint'])}</code>"],
        [f"<b>{sc('Runtime')}</b>", runtime_badge(bot["runtime"])],
        [f"<b>{sc('Auto-Restart')}</b>", f"🟢 {sc('ON')}" if ar_on else f"🔴 {sc('OFF')}"],
        [f"<b>{sc('Restarts')}</b>", f"<code>{bot.get('restart_count', 0)}</code>"],
    ]
    btns = [
        [
            r_btn("✏️ Rename", callback_data=f"bot:rename:{bid}", style="primary"),
            r_btn("📄 Entrypoint", callback_data=f"bot:entry:{bid}"),
        ],
        [
            r_btn("♻️ Update Files", callback_data=f"bot:update:{bid}"),
            r_btn("📦 Auto Deps", callback_data=f"bot:deps:{bid}"),
        ],
        [
            r_btn("📥 Install Pkg", callback_data=f"bot:pkg:{bid}", style="primary"),
            r_btn(f"🔁 Auto: {'ON' if ar_on else 'OFF'}", callback_data=f"bot:ar:{bid}", style="success" if ar_on else None),
        ],
        [r_btn("⬅️ Back to Bot", callback_data=f"bot:view:{bid}", style="link")],
    ]
    return r_h(f"⚙️ {sc('Config')} — {esc(bot['name'])}", small_caps=False) + r_hr() + r_table(rows, headers=["Setting", "Value"]) + r_btn_rows(btns)


def build_logs_card(bot: dict[str, Any], log_text: str, lines: int = 60) -> str:
    bid = bot["id"]
    safe_log = clip(log_text.strip() or "(No logs recorded yet.)", 3500, keep_tail=True)
    btns = [
        [
            r_btn("🔄 Refresh", callback_data=f"bot:logs:{bid}", style="primary"),
            r_btn("📥 Download", callback_data=f"bot:logdl:{bid}", style="success"),
            r_btn("🧹 Clear", callback_data=f"bot:logclr:{bid}", style="danger"),
        ],
        [r_btn("⬅️ Back to Bot", callback_data=f"bot:view:{bid}", style="link")],
    ]
    return (
        r_h(f"📜 {sc('Logs')} — {esc(bot['name'])}", small_caps=False)
        + r_hr()
        + r_quote(r_code(safe_log, "log"), expandable=True)
        + r_btn_rows(btns)
        + r_footer(f"Showing last {lines} lines")
    )


def build_env_card(bot: dict[str, Any], env_vars: dict[str, str], *, reveal: bool = False, notice: str = "") -> str:
    bid = bot["id"]
    banner = r_aside(notice) if notice else ""
    if not env_vars:
        body = r_aside(sc_text("No variables set yet. Tap <b>Set Vars</b> to add <code>KEY=VALUE</code> pairs."))
        btns = [
            [r_btn("➕ Set Vars", callback_data=f"bot:envadd:{bid}", style="primary")],
            [r_btn("⬅️ Back to Bot", callback_data=f"bot:view:{bid}", style="link")],
        ]
    else:
        rows = [
            [f"<code>{esc(k)}</code>", f"<code>{esc(clip(v if reveal else mask_secret(v), 64))}</code>"]
            for k, v in env_vars.items()
        ]
        body = r_table(rows, headers=["Key", "Value"], caption=f"{len(env_vars)} variable(s)")
        btns = [
            [
                r_btn("➕ Set Vars", callback_data=f"bot:envadd:{bid}", style="primary"),
                r_btn("🙈 Hide" if reveal else "👁 Reveal", callback_data=f"bot:env:{bid}:{0 if reveal else 1}"),
            ],
            [
                r_btn("🗑 Delete Key", callback_data=f"bot:envdel:{bid}", style="danger"),
                r_btn("🔄 Restart", callback_data=f"bot:restart:{bid}", style="success"),
            ],
            [r_btn("⬅️ Back to Bot", callback_data=f"bot:view:{bid}", style="link")],
        ]
    note = r_footer("Restart your bot after changing env vars." if not reveal else "Values shown temporarily — tap Hide when done.")
    return r_h(f"🔑 {sc('Env Vars')} — {esc(bot['name'])}", small_caps=False) + r_hr() + banner + body + r_btn_rows(btns) + note


def build_server_status_card(
    sys_stats: dict[str, Any],
    db_stats: dict[str, int] | None = None,
    *,
    title: str = "📊 Server Status",
    refresh_cb: str = "nav:status",
    back_cb: str | None = None,
) -> str:
    sys_table = r_table(
        [
            [f"<b>{sc('CPU')}</b>", f"<code>{sys_stats['cpu_percent']:.1f}%</code>", f"<code>{progress_bar(sys_stats['cpu_percent'])}</code>"],
            [f"<b>{sc('RAM')}</b>", f"<code>{format_bytes(sys_stats['ram_used'])}</code>", f"<code>{progress_bar(sys_stats['ram_percent'])}</code>"],
            [f"<b>{sc('Disk')}</b>", f"<code>{format_bytes(sys_stats['disk_used'])}</code>", f"<code>{progress_bar(sys_stats['disk_percent'])}</code>"],
        ],
        headers=["Metric", "Used", "Load"],
        aligns=["left", "right", "left"],
        caption=f"Uptime: {format_seconds(sys_stats['uptime_seconds'])} · Py {sys_stats['python_version']} · Node {sys_stats['node_version']}",
    )
    db_block = ""
    if db_stats:
        db_block = r_table(
            [
                [f"<b>{sc('Users')}</b>", f"<code>{db_stats['users_total']}</code>", f"✅ {db_stats['users_approved']} · 🟡 {db_stats['users_pending']} · 🚫 {db_stats['users_banned']}"],
                [f"<b>{sc('Bots')}</b>", f"<code>{db_stats['bots_total']}</code>", f"🟢 {db_stats['bots_running']} · 🔴 {db_stats['bots_stopped']} · 💥 {db_stats['bots_crashed']}"],
            ],
            headers=["Scope", "Total", "Breakdown"],
            aligns=["left", "right", "left"],
            caption="Platform",
        )
    row = [r_btn("🔄 Refresh", callback_data=refresh_cb, style="primary")]
    if back_cb:
        row.append(r_btn("⬅️ Back", callback_data=back_cb, style="link"))
    return (
        r_h(esc(title))
        + r_hr()
        + sys_table
        + db_block
        + r_btn_rows([row])
        + r_footer(f"{BRAND_TAG} • {sc('Synced')} {format_ist_now()}", small_caps=False)
    )


def build_help_card() -> str:
    table = r_table(
        [
            ["<code>/start</code>", sc("Open dashboard & bottom menu")],
            ["<code>/mybots</code>", sc("Manage your hosted bots")],
            ["<code>/upload</code>", sc("Upload formats & size limit")],
            ["<code>/status</code>", sc("Live CPU, RAM & Disk monitor")],
            ["<code>/cancel</code>", sc("Abort current input step")],
        ],
        headers=["Command", "Action"],
    )
    return (
        r_h("📚 Quick Guide")
        + r_hr()
        + table
        + r_details(
            "Hosting Tips",
            r_p(sc_text("• Upload <code>.py</code>, <code>.js</code>, or <code>.zip</code> directly in chat."))
            + r_p(sc_text("• Missing Python/Node packages are auto-detected and installed."))
            + r_p(sc_text("• Use <b>Config → Rename</b> or <b>Install Pkg</b> anytime.")),
        )
        + back_row("nav:home", "⬅️ Home")
        + r_footer(f"{BRAND_TAG} • {sc('Cloud Bot Platform')}", small_caps=False)
    )


def build_admin_home_card(stats: dict[str, int], sys_stats: dict[str, Any], *, fj: str, auto_app: bool, maint: bool) -> str:
    pending = stats["pending_requests"]
    overview = r_table(
        [
            [f"<b>{sc('Approvals')}</b>", f"🟡 <b>{pending}</b> {sc('pending')}", f"<b>{sc('Users')}</b>", f"{stats['users_approved']}/{stats['users_total']}"],
            [f"<b>{sc('Bots')}</b>", f"🟢 <b>{stats['bots_running']}</b>/{stats['bots_total']}", f"<b>{sc('CPU / RAM')}</b>", f"{sys_stats['cpu_percent']:.0f}% / {sys_stats['ram_percent']:.0f}%"],
            [f"<b>{sc('Force-Join')}</b>", f"<code>{esc(fj or 'Off')}</code>", f"<b>{sc('Mode')}</b>", f"🛠 {sc('Maint')}" if maint else (sc("Auto") if auto_app else f"🔒 {sc('Gate')}")],
        ],
        headers=["Metric", "Value", "Metric", "Value"],
        caption="Live Control Center",
    )
    btns = [
        [
            r_btn(f"📨 Requests ({pending})" if pending else "📨 Requests", callback_data="adm:reqs:0", style="danger" if pending else None),
            r_btn("👥 Users", callback_data="adm:users:all:0", style="primary"),
        ],
        [
            r_btn("🤖 All Bots", callback_data="adm:bots:all:0"),
            r_btn("📣 Broadcast", callback_data="adm:bc"),
        ],
        [
            r_btn("📢 Force-Join", callback_data="adm:fj"),
            r_btn("⚙️ Settings", callback_data="adm:settings"),
        ],
        [r_btn("🔄 Refresh", callback_data="adm:refresh", style="link")],
    ]
    return (
        r_h(f"🛡 {BRAND_TAG} · {sc('Admin')}", small_caps=False)
        + r_hr()
        + overview
        + r_btn_rows(btns)
        + r_footer(f"{BRAND_TAG} • {sc('Synced')} {format_ist_now()}", small_caps=False)
    )


def build_admin_user_card(user: dict[str, Any], bot_count: int, running_count: int) -> str:
    uid = int(user["user_id"])
    status = user.get("status", "new")
    link = user_display_link(uid, user.get("first_name", ""), user.get("username", ""))
    slots = "∞" if user.get("is_admin") else str(user.get("max_slots", 0))
    rows = [
        [f"<b>{sc('User')}</b>", link],
        [f"<b>{sc('ID')}</b>", f"<code>{uid}</code>"],
        [f"<b>{sc('Status')}</b>", user_status_badge(status, bool(user.get("is_admin")))],
        [f"<b>{sc('Slots')}</b>", f"<code>{bot_count}/{slots}</code> · 🟢 {running_count}"],
        [f"<b>{sc('Last Seen')}</b>", f"<code>{esc(user.get('last_seen_at', ''))}</code>"],
    ]
    if status == "banned" and user.get("ban_reason"):
        rows.append([f"<b>{sc('Reason')}</b>", esc(clip(user["ban_reason"], 120))])

    btns: list[list[str]] = []
    act_row: list[str] = []
    if status != "approved":
        act_row.append(r_btn("✅ Approve", callback_data=f"adm:uact:{uid}:approve", style="success"))
    if status == "approved" and not user.get("is_admin"):
        act_row.append(r_btn("↩️ Revoke", callback_data=f"adm:uact:{uid}:revoke"))
    if status != "banned" and not user.get("is_admin"):
        act_row.append(r_btn("🚫 Ban", callback_data=f"adm:uact:{uid}:ban", style="danger"))
    if act_row:
        btns.append(act_row)

    btns.append(
        [
            r_btn("➖ 1 Slot", callback_data=f"adm:uslot:{uid}:-1"),
            r_btn("➕ 1 Slot", callback_data=f"adm:uslot:{uid}:1", style="primary"),
            r_btn("➕ 5", callback_data=f"adm:uslot:{uid}:5", style="success"),
        ]
    )
    btns.append(
        [
            r_btn("🤖 Bots", callback_data=f"adm:ubots:{uid}"),
            r_btn("⬅️ Users", callback_data="adm:users:all:0", style="link"),
        ]
    )
    return r_h("👤 User Profile") + r_hr() + r_table(rows, headers=["Field", "Value"]) + r_btn_rows(btns)


def build_confirm_delete_card(bot: dict[str, Any]) -> str:
    bid = bot["id"]
    rows = [
        [f"<b>{sc('Bot')}</b>", f"<b>{esc(bot['name'])}</b>"],
        [f"<b>{sc('ID')}</b>", f"<code>{bid}</code>"],
        [f"<b>{sc('Runtime')}</b>", runtime_badge(bot["runtime"])],
    ]
    btns = [
        [
            r_btn("🗑 Delete Permanently", callback_data=f"bot:delok:{bid}", style="danger"),
            r_btn("Cancel", callback_data=f"bot:view:{bid}", style="link"),
        ]
    ]
    return (
        r_h("🗑 Confirm Deletion")
        + r_hr()
        + r_table(rows, headers=["Target", "Value"])
        + r_aside(sc_text("This stops the process and permanently removes all files, logs, venv, and env vars."))
        + r_btn_rows(btns)
    )
