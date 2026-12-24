# 🚀 Telegram Cloud Hosting Bot

Ek full-featured **Telegram Bot Hosting Platform** jo Python (`.py`), Node.js (`.js`), aur `.zip` projects ko host, manage, monitor, aur auto-restart karta hai — **Authorized Request Approval System**, **Rich HTML UI messages**, **Isolated venv/npm installs**, aur **Full Admin Panel** ke saath.

---

## ✨ Features

- **Authorized Request & Approval System**
  - Naye users bot use karne se pehle **Request Access (Quick)** ya **Request With Note** submit karte hain.
  - Sabhi admins ko rich HTML notification card milta hai with **Approve (2 / 5 slots)**, **Reject**, aur **Ban User** buttons.
  - Ek admin ke decision lene par baaki sabhi admins ke cards automatically update ho jaate hain (zero double-processing!).
  - User ko rich **Approved / Rejected / Banned** notification milta hai with direct **Open Dashboard** button.
- **Bot API 10.3 Rich Messages & Minimal Controls**
  - Native **`sendRichMessage`** / `editMessageText(rich_message=...)` with bordered, striped, compact **tables** (`<table bordered striped compact>`), headings (`<h3>`), callout banners (`<aside>`), collapsible `<details>`, expandable `<blockquote expandable>` log viewers, and `<footer>` notes.
  - Inline colored pill buttons (`<tg-button-row>` with `primary`, `success`, `danger`, `link` styles) + automatic legacy HTML fallback (`InlineKeyboardMarkup`) if ever needed.
  - Sleek **styled persistent `ReplyKeyboardMarkup`** bottom bar (`📤 Deploy`, `🤖 My Bots`, `📊 Status`, aur admins ke liye `🛡 Admin`) — faltu duplicate buttons removed!
  - Bot Control Panel keeps only essential actions upfront; Entrypoint / Update Files / Reinstall / Auto-Restart neatly tucked into **`⚙️ Config`**.
- **Python & Node.js Hosting Engine**
  - Supports `.py`, `.js`, `.mjs`, `.cjs`, aur `.zip` uploads (Zip Slip, symlink, aur zip bomb protection + GitHub wrapper folder auto-flatten).
  - Har Python bot ko apna **isolated `venv`** milta hai + automatic `requirements.txt` installation.
  - Node.js projects ke liye automatic `package.json` → `npm install`.
  - **Sanitized child environment:** host bot ka `BOT_TOKEN` aur `ADMIN_IDS` kabhi hosted scripts ko leak nahi hota!
- **Full Inline Control Panel per Bot**
  - **Start / Stop / Restart** (process-group termination so child processes orphan na hon)
  - **Live Logs** (40 / 120 expandable tail lines, `.log` download, Clear Logs)
  - **Env Vars Manager** (single or multi-line `.env` paste, masked by default, reveal toggle, auto-deletes user's secret message!)
  - **Entrypoint Picker**, **Reinstall Deps**, **Update Files** (env vars preserved!), **Auto-Restart toggle**, aur **Delete Confirmation**
- **Background Watchdog**
  - Har 15s (configurable) crashed bots detect karke auto-restart karta hai (with max retry cap + rich user alerts).
  - Per-bot RAM limit enforcement (`MAX_BOT_RAM_MB`) server stability ke liye.
  - Host restart ke baad running bots ko re-adopt karta hai (`pid_create_time` check ke saath).
- **Admin Control Panel (`/admin`)**
  - Pending approvals queue (Prev/Next + instant Approve/Reject/Ban)
  - User management (filters, search by ID/username, Approve/Revoke/Ban/Unban, adjust slots, inspect user's bots)
  - All hosted bots overview (Running/Stopped/Crashed filters)
  - Rich **Broadcast Wizard** (text/photo/document preview, Approved vs All Non-Banned)
  - Live **Force-Join Channel** config (`@username` or `-100...` ID, custom invite URL, **Test Bot Admin** check)
  - Live **Settings** (Auto-Approve toggle, Maintenance Mode toggle, Default Slots)

---

## ⚡ Quick Setup

### 1. Prerequisites
- Python **3.11+** (`python3 -m venv` available)
- Node.js **18+** & `npm` (optional, for hosting `.js` bots)
- A bot token from [@BotFather](https://t.me/BotFather)
- Your numeric Telegram User ID (e.g. from [@userinfobot](https://t.me/userinfobot))

### 2. Install dependencies
```bash
cd telegram-hosting-bot
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### 3. Configure `.env`
```bash
cp .env.example .env
nano .env
```
Minimum required values:
```env
BOT_TOKEN=123456789:ABCDEF_your_bot_token
ADMIN_IDS=987654321
```
*(Multiple admins: comma-separated, e.g. `ADMIN_IDS=111111,222222`.)*

### 4. Run the bot
```bash
.venv/bin/python bot.py
```

---

## 🛠 Running 24/7 with systemd (Linux VPS)

Create `/etc/systemd/system/hosting-bot.service`:
```ini
[Unit]
Description=Telegram Cloud Hosting Bot
After=network.target

[Service]
Type=simple
User=YOUR_LINUX_USER
WorkingDirectory=/path/to/telegram-hosting-bot
ExecStart=/path/to/telegram-hosting-bot/.venv/bin/python bot.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
```
Enable & start:
```bash
sudo systemctl daemon-reload
sudo systemctl enable --now hosting-bot
sudo journalctl -u hosting-bot -f
```

---

## 🔒 Security Notes

- **Important:** Subprocess hosting runs user-uploaded code directly on the host OS (under the bot's Linux user). Only approve **trusted users** via the built-in Approval System!
- For untrusted public users, run the bot inside a dedicated unprivileged VM/user or switch hosted apps to Docker containers with CPU/RAM/network cgroups.
- Built-in safeguards already active:
  - Strict admin approval gate before anyone can upload/run code
  - Host `BOT_TOKEN` & sensitive env vars stripped from every child process
  - Isolated Python virtual environment per bot
  - Safe ZIP extraction (Zip Slip, symlinks, special files, zip bombs blocked)
  - Per-bot RAM watchdog & process-group termination
  - Automatic deletion of secret messages when adding Env Vars
- Standard Telegram Bot API limits `getFile` downloads to **20 MB**.

---

## 🧪 Run Tests

```bash
.venv/bin/python -m unittest discover -s tests -v
```
