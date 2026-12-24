"""Isolated Python & Node.js bot hosting engine: zip extraction, venv/npm installs, process control, and watchdog."""

from __future__ import annotations

import ast
import asyncio
import json
import logging
import os
import platform
import re
import shutil
import signal
import stat
import subprocess
import sys
import time
import zipfile
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable

import psutil

from config import Config
from database import Database, utc_now

logger = logging.getLogger(__name__)

SKIP_DIRS = {"node_modules", "venv", ".venv", "__pycache__", ".git", ".pytest_cache"}
PY_ENTRY_PRIORITY = ("main.py", "bot.py", "app.py", "run.py", "start.py", "index.py", "server.py")
JS_ENTRY_PRIORITY = ("index.js", "main.js", "bot.js", "app.js", "server.js", "start.js")
ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
PKG_SPEC_RE = re.compile(r"^[A-Za-z0-9@][A-Za-z0-9._\-/\[\]=<>!~,+@]*$")

# Maps Python import names whose PyPI package name differs.
IMPORT_TO_PIP = {
    "telebot": "pyTelegramBotAPI",
    "telegram": "python-telegram-bot",
    "bs4": "beautifulsoup4",
    "PIL": "Pillow",
    "cv2": "opencv-python",
    "yaml": "PyYAML",
    "dotenv": "python-dotenv",
    "Crypto": "pycryptodome",
    "Cryptodome": "pycryptodomex",
    "dateutil": "python-dateutil",
    "sklearn": "scikit-learn",
    "jwt": "PyJWT",
    "magic": "python-magic",
    "dns": "dnspython",
    "attr": "attrs",
    "nacl": "PyNaCl",
    "googleapiclient": "google-api-python-client",
    "discord": "discord.py",
    "docx": "python-docx",
    "pptx": "python-pptx",
    "serial": "pyserial",
    "fitz": "PyMuPDF",
    "wx": "wxPython",
    "MySQLdb": "mysqlclient",
    "psycopg2": "psycopg2-binary",
    "bson": "pymongo",
    "pymongo": "pymongo",
    "socks": "PySocks",
    "websocket": "websocket-client",
    "youtube_dl": "youtube-dl",
    "yt_dlp": "yt-dlp",
    "slugify": "python-slugify",
    "jose": "python-jose",
    "multipart": "python-multipart",
}

NODE_BUILTINS = {
    "assert", "async_hooks", "buffer", "child_process", "cluster", "console",
    "constants", "crypto", "dgram", "diagnostics_channel", "dns", "domain",
    "events", "fs", "http", "http2", "https", "inspector", "module", "net",
    "os", "path", "perf_hooks", "process", "punycode", "querystring", "readline",
    "repl", "stream", "string_decoder", "sys", "timers", "tls", "trace_events",
    "tty", "url", "util", "v8", "vm", "wasi", "worker_threads", "zlib",
}

NotifyCallback = Callable[[int, str, str | None], Awaitable[None]]


class ArchiveError(ValueError):
    """Raised when an uploaded archive fails safety checks."""


class ProcessError(RuntimeError):
    """Raised when starting, installing, or configuring a hosted bot fails."""


def _timestamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def _safe_folder_name(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", raw.strip()).strip("._")
    return cleaned[:48] or "bot"


def extract_zip_safely(
    zip_path: Path,
    dest_dir: Path,
    *,
    max_files: int = 1000,
    max_bytes: int = 150 * 1024 * 1024,
) -> int:
    """Safely extract a zip archive protecting against Zip Slip, symlinks, and zip bombs."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_resolved = dest_dir.resolve()
    extracted_files = 0
    total_bytes = 0

    try:
        zf_ctx = zipfile.ZipFile(zip_path, "r")
    except zipfile.BadZipFile as exc:
        raise ArchiveError("Invalid or corrupted ZIP archive.") from exc

    with zf_ctx as zf:
        members = zf.infolist()
        if len(members) > max_files:
            raise ArchiveError(f"Archive contains too many entries ({len(members)} > {max_files}).")

        # Validate entries before writing anything.
        valid_members: list[zipfile.ZipInfo] = []
        declared_total = 0
        for info in members:
            name = info.filename.replace("\\", "/")
            if not name or name.startswith("/") or re.match(r"^[A-Za-z]:", name):
                raise ArchiveError(f"Unsafe absolute path in archive: {info.filename}")
            parts = [p for p in name.split("/") if p not in ("", ".")]
            if any(p == ".." for p in parts):
                raise ArchiveError(f"Path traversal detected in archive: {info.filename}")
            if not parts or parts[0] == "__MACOSX" or parts[-1] == ".DS_Store":
                continue

            mode = (info.external_attr >> 16) & 0xFFFF
            if mode and stat.S_ISLNK(mode):
                raise ArchiveError(f"Symlinks are not allowed in archive: {info.filename}")
            if mode and (stat.S_ISFIFO(mode) or stat.S_ISBLK(mode) or stat.S_ISCHR(mode) or stat.S_ISSOCK(mode)):
                raise ArchiveError(f"Special device file not allowed in archive: {info.filename}")

            declared_total += max(0, info.file_size)
            if declared_total > max_bytes:
                raise ArchiveError(f"Archive exceeds maximum extracted size ({max_bytes // (1024 * 1024)} MB).")
            valid_members.append(info)

        if not valid_members:
            raise ArchiveError("Archive is empty.")

        # Stream extraction while counting actual written bytes to catch forged zip headers.
        for info in valid_members:
            rel_path = Path(*[p for p in info.filename.replace("\\", "/").split("/") if p not in ("", ".")])
            target = (dest_resolved / rel_path).resolve()
            if not target.is_relative_to(dest_resolved):
                raise ArchiveError(f"Archive member escapes target directory: {info.filename}")

            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue

            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src, open(target, "wb") as dst:
                while True:
                    chunk = src.read(65536)
                    if not chunk:
                        break
                    total_bytes += len(chunk)
                    if total_bytes > max_bytes:
                        raise ArchiveError(
                            f"Archive exceeded maximum extracted size ({max_bytes // (1024 * 1024)} MB)."
                        )
                    dst.write(chunk)
            extracted_files += 1

    _flatten_single_root_dir(dest_resolved)
    return extracted_files


def _flatten_single_root_dir(dest_dir: Path) -> None:
    entries = list(dest_dir.iterdir())
    if len(entries) == 1 and entries[0].is_dir():
        wrapper = entries[0]
        # Avoid flattening if the lone folder is literally a package name with no root manifest?
        # Wait: standard GitHub archives wrap everything in `repo-main/`, so flattening makes
        # requirements.txt / package.json / bot.py sit directly inside app/.
        temp_items = list(wrapper.iterdir())
        if not temp_items:
            return
        for item in temp_items:
            target = dest_dir / item.name
            if target.exists():
                return
        for item in temp_items:
            shutil.move(str(item), str(dest_dir / item.name))
        shutil.rmtree(wrapper, ignore_errors=True)


def list_entrypoints(app_dir: Path) -> list[str]:
    """List candidate Python and Node.js entrypoint files relative to app_dir."""
    if not app_dir.exists():
        return []
    candidates: list[str] = []
    for root, dirs, files in os.walk(app_dir):
        dirs[:] = [d for d in sorted(dirs) if d not in SKIP_DIRS]
        for fname in sorted(files):
            ext = Path(fname).suffix.lower()
            if ext in {".py", ".js", ".mjs", ".cjs"}:
                rel = Path(root, fname).relative_to(app_dir).as_posix()
                candidates.append(rel)

    def sort_key(rel: str) -> tuple[int, int, str]:
        depth = rel.count("/")
        name = Path(rel).name.lower()
        if depth == 0 and name in PY_ENTRY_PRIORITY:
            return (0, PY_ENTRY_PRIORITY.index(name), rel)
        if depth == 0 and name in JS_ENTRY_PRIORITY:
            return (1, JS_ENTRY_PRIORITY.index(name), rel)
        return (2 + depth, 0, rel)

    return sorted(candidates, key=sort_key)


def detect_runtime_and_entrypoint(app_dir: Path, preferred_file: str | None = None) -> tuple[str, str]:
    """Detect runtime ('python' or 'node') and best entrypoint file."""
    if preferred_file:
        ext = Path(preferred_file).suffix.lower()
        runtime = "node" if ext in {".js", ".mjs", ".cjs"} else "python"
        return runtime, preferred_file

    candidates = list_entrypoints(app_dir)
    if not candidates:
        raise ProcessError("No Python (.py) or Node.js (.js/.mjs/.cjs) entrypoint file found.")

    # Check common top-level Python files first.
    top_level = {Path(c).name.lower(): c for c in candidates if "/" not in c}
    for name in PY_ENTRY_PRIORITY:
        if name in top_level:
            return "python", top_level[name]

    # Check package.json main / start script for Node.js projects.
    pkg_json = app_dir / "package.json"
    if pkg_json.is_file():
        try:
            data = json.loads(pkg_json.read_text(encoding="utf-8", errors="replace"))
            main_entry = data.get("main")
            if isinstance(main_entry, str) and main_entry.strip():
                norm = main_entry.strip().lstrip("./")
                if (app_dir / norm).is_file():
                    return "node", norm
            start_cmd = (data.get("scripts") or {}).get("start", "")
            if isinstance(start_cmd, str):
                match = re.search(r"node\s+([./\w-]+\.(?:js|mjs|cjs))", start_cmd)
                if match:
                    norm = match.group(1).lstrip("./")
                    if (app_dir / norm).is_file():
                        return "node", norm
        except (OSError, json.JSONDecodeError):
            pass

    for name in JS_ENTRY_PRIORITY:
        if name in top_level:
            return "node", top_level[name]

    first = candidates[0]
    ext = Path(first).suffix.lower()
    return ("node" if ext in {".js", ".mjs", ".cjs"} else "python"), first


def parse_env_text(raw: str) -> tuple[dict[str, str], list[str]]:
    """Parse KEY=VALUE lines (supports optional quotes and export prefix)."""
    parsed: dict[str, str] = {}
    errors: list[str] = []
    for idx, line in enumerate(raw.splitlines(), start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("export "):
            stripped = stripped[7:].strip()
        if "=" not in stripped:
            errors.append(f"Line {idx}: missing '='")
            continue
        key, val = stripped.split("=", 1)
        key = key.strip()
        val = val.strip()
        if not ENV_KEY_RE.match(key):
            errors.append(f"Line {idx}: invalid key '{key}'")
            continue
        if len(val) >= 2 and val[0] == val[-1] and val[0] in {'"', "'"}:
            val = val[1:-1]
        parsed[key] = val
    return parsed, errors


def detect_python_packages(app_dir: Path) -> list[str]:
    """Scan .py files with AST to detect third-party PyPI packages when requirements.txt is missing."""
    local_modules: set[str] = set()
    py_files: list[Path] = []
    for root, dirs, files in os.walk(app_dir):
        dirs[:] = [d for d in sorted(dirs) if d not in SKIP_DIRS]
        for fname in files:
            p = Path(root, fname)
            if p.suffix == ".py":
                py_files.append(p)
                if p.parent == app_dir:
                    local_modules.add(p.stem)
        if Path(root) == app_dir:
            for d in dirs:
                if (app_dir / d / "__init__.py").is_file():
                    local_modules.add(d)

    stdlib = set(sys.stdlib_module_names)
    found: list[str] = []
    seen: set[str] = set()
    for p in py_files:
        try:
            tree = ast.parse(p.read_text(encoding="utf-8", errors="replace"))
        except (OSError, SyntaxError):
            continue
        for node in ast.walk(tree):
            top: str | None = None
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    _record_pip_pkg(top, stdlib, local_modules, seen, found)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                top = node.module.split(".")[0]
                _record_pip_pkg(top, stdlib, local_modules, seen, found)
    return found


def _record_pip_pkg(
    mod: str,
    stdlib: set[str],
    local_modules: set[str],
    seen: set[str],
    found: list[str],
) -> None:
    if not mod or mod.startswith("_") or mod in stdlib or mod in local_modules:
        return
    pkg = IMPORT_TO_PIP.get(mod, mod)
    if not PKG_SPEC_RE.match(pkg):
        return
    low = pkg.lower()
    if low not in seen:
        seen.add(low)
        found.append(pkg)


_NODE_REQ_RE = re.compile(r"""require\(\s*['"]([^'"]+)['"]\s*\)""")
_NODE_IMP_RE = re.compile(r"""^\s*import\s+(?:[\s\S]*?\s+from\s+)?['"]([^'"]+)['"]""", re.MULTILINE)


def detect_node_packages(app_dir: Path) -> list[str]:
    """Scan .js/.mjs/.cjs files to detect third-party npm packages when package.json is missing."""
    found: list[str] = []
    seen: set[str] = set()
    for root, dirs, files in os.walk(app_dir):
        dirs[:] = [d for d in sorted(dirs) if d not in SKIP_DIRS]
        for fname in files:
            p = Path(root, fname)
            if p.suffix.lower() not in {".js", ".mjs", ".cjs"}:
                continue
            try:
                content = p.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for raw in list(_NODE_REQ_RE.findall(content)) + list(_NODE_IMP_RE.findall(content)):
                if raw.startswith((".", "/", "node:")):
                    continue
                if raw.startswith("@"):
                    parts = raw.split("/")
                    pkg = "/".join(parts[:2]) if len(parts) >= 2 else raw
                else:
                    pkg = raw.split("/")[0]
                if pkg in NODE_BUILTINS or not PKG_SPEC_RE.match(pkg):
                    continue
                if pkg not in seen:
                    seen.add(pkg)
                    found.append(pkg)
    return found


def summarize_last_error(log_text: str) -> str:
    """Extract a concise human-readable crash reason from recent bot logs."""
    lines = [ln.strip() for ln in log_text.splitlines() if ln.strip()]
    for ln in reversed(lines):
        if "ModuleNotFoundError:" in ln or "ImportError:" in ln:
            return ln.replace("ModuleNotFoundError:", "Missing:").strip()[:90]
        if "SyntaxError:" in ln:
            return ln[:90]
        if "InvalidToken" in ln or "Unauthorized" in ln:
            return "Invalid bot token / Unauthorized"
        if "Error:" in ln or "Exception:" in ln:
            return ln[:90]
        if "Cannot find module" in ln:
            return ln[:90]
    return ""


def _format_node_version(node_exe: str | None) -> str:
    if not node_exe:
        return "Not installed"
    try:
        out = subprocess.check_output([node_exe, "--version"], text=True, timeout=3).strip()
        return out or "Available"
    except Exception:
        return "Available"


class ProcessManager:
    """Manages hosted bot filesystems, isolated virtualenvs, npm installs, and subprocess lifecycles."""

    def __init__(self, config: Config, db: Database) -> None:
        self.config = config
        self.db = db
        self.started_at = time.monotonic()
        self._node_version = _format_node_version(config.node_executable)
        self._procs: dict[str, subprocess.Popen[bytes]] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._active_installs: set[str] = set()
        self._started_monotonic: dict[str, float] = {}
        # Prime psutil CPU percent calculation.
        try:
            psutil.cpu_percent(interval=None)
        except Exception:
            pass

    def _bot_lock(self, bot_id: str) -> asyncio.Lock:
        lock = self._locks.get(bot_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[bot_id] = lock
        return lock

    def get_app_dir(self, bot: dict[str, Any]) -> Path:
        return Path(bot["work_dir"]) / "app"

    def get_venv_dir(self, bot: dict[str, Any]) -> Path:
        return Path(bot["work_dir"]) / "venv"

    def get_log_path(self, bot: dict[str, Any]) -> Path:
        log_dir = Path(bot["work_dir"]) / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        return log_dir / "bot.log"

    def _append_log(self, bot: dict[str, Any], message: str) -> None:
        log_path = self.get_log_path(bot)
        self._rotate_log_if_needed(log_path)
        with open(log_path, "a", encoding="utf-8", errors="replace") as fh:
            fh.write(f"\n[{_timestamp()}] {message}\n")

    def _rotate_log_if_needed(self, log_path: Path) -> None:
        try:
            if log_path.exists() and log_path.stat().st_size > self.config.log_max_bytes:
                backup = log_path.with_suffix(".log.old")
                if backup.exists():
                    backup.unlink(missing_ok=True)
                log_path.rename(backup)
        except OSError:
            pass

    def read_log_tail(self, bot: dict[str, Any], lines: int = 40) -> str:
        log_path = self.get_log_path(bot)
        if not log_path.exists():
            return ""
        try:
            with open(log_path, "r", encoding="utf-8", errors="replace") as fh:
                tail = deque(fh, maxlen=max(1, min(lines, 500)))
            return "".join(tail)
        except OSError as exc:
            return f"Unable to read logs: {exc}"

    def clear_log(self, bot: dict[str, Any]) -> None:
        log_path = self.get_log_path(bot)
        with open(log_path, "w", encoding="utf-8") as fh:
            fh.write(f"[{_timestamp()}] Logs cleared by user.\n")

    def _build_sanitized_env(self, bot: dict[str, Any]) -> dict[str, str]:
        """Create a minimal child environment that never leaks host bot secrets."""
        app_dir = self.get_app_dir(bot)
        venv_bin = self.get_venv_dir(bot) / "bin"
        base_path_parts = []
        if bot["runtime"] == "python" and venv_bin.exists():
            base_path_parts.append(str(venv_bin))
        if self.config.node_executable:
            node_dir = str(Path(self.config.node_executable).parent)
            if node_dir not in base_path_parts:
                base_path_parts.append(node_dir)
        base_path_parts.append("/usr/local/bin:/usr/bin:/bin")

        tmp_dir = Path(bot["work_dir"]) / "tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)

        env: dict[str, str] = {
            "PATH": ":".join(base_path_parts),
            "HOME": str(app_dir),
            "TMPDIR": str(tmp_dir),
            "LANG": os.getenv("LANG", "C.UTF-8"),
            "LC_ALL": os.getenv("LC_ALL", "C.UTF-8"),
            "PYTHONUNBUFFERED": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PIP_NO_CACHE_DIR": "1",
            "NODE_NO_WARNINGS": "1",
        }
        # Inject only user-defined env vars for this specific bot.
        user_env = self.db.get_bot_env(bot["id"])
        for k, v in user_env.items():
            if ENV_KEY_RE.match(k):
                env[k] = v
        return env

    # ── File Provisioning ───────────────────────────────────────────────────────

    async def prepare_new_bot(
        self,
        *,
        user_id: int,
        uploaded_path: Path,
        original_filename: str,
    ) -> tuple[dict[str, Any], list[str]]:
        """Create workspace, unpack uploaded .py/.js/.zip file, register bot, return (bot, notices)."""
        bot_id = self.db.generate_bot_id()
        work_dir = (self.config.bots_dir / str(user_id) / bot_id).resolve()
        app_dir = work_dir / "app"
        app_dir.mkdir(parents=True, exist_ok=True)
        (work_dir / "logs").mkdir(parents=True, exist_ok=True)

        try:
            notices = await asyncio.to_thread(self._unpack_upload, uploaded_path, original_filename, app_dir)
            preferred = None if original_filename.lower().endswith(".zip") else _safe_folder_name(original_filename)
            runtime, entrypoint = detect_runtime_and_entrypoint(app_dir, preferred_file=preferred)
            if runtime == "node" and not self.config.node_executable:
                raise ProcessError("Node.js runtime is not installed on this server.")
            bot_name = _safe_folder_name(Path(original_filename).stem)
            bot = self.db.create_bot(
                bot_id=bot_id,
                user_id=user_id,
                name=bot_name,
                runtime=runtime,
                entrypoint=entrypoint,
                work_dir=str(work_dir),
                status="stopped",
            )
            self._append_log(bot, f"Uploaded '{original_filename}' ({runtime}, entrypoint={entrypoint}).")
            return bot, notices
        except Exception:
            shutil.rmtree(work_dir, ignore_errors=True)
            raise

    async def update_bot_files(
        self,
        bot_id: str,
        *,
        uploaded_path: Path,
        original_filename: str,
    ) -> tuple[dict[str, Any], list[str]]:
        """Replace a bot's app files while keeping its env vars, ID, and settings."""
        async with self._bot_lock(bot_id):
            bot = self.db.get_bot(bot_id)
            if not bot:
                raise ProcessError("Bot not found.")
            if self.is_bot_alive(bot):
                await self._stop_bot_unlocked(bot)

            work_dir = Path(bot["work_dir"])
            app_dir = work_dir / "app"
            staging_dir = work_dir / f"app_staging_{int(time.time())}"
            staging_dir.mkdir(parents=True, exist_ok=True)

            try:
                notices = await asyncio.to_thread(
                    self._unpack_upload, uploaded_path, original_filename, staging_dir
                )
                preferred = None if original_filename.lower().endswith(".zip") else _safe_folder_name(original_filename)
                runtime, entrypoint = detect_runtime_and_entrypoint(staging_dir, preferred_file=preferred)
                if runtime == "node" and not self.config.node_executable:
                    raise ProcessError("Node.js runtime is not installed on this server.")

                backup_dir = work_dir / f"app_old_{int(time.time())}"
                if app_dir.exists():
                    app_dir.rename(backup_dir)
                staging_dir.rename(app_dir)
                shutil.rmtree(backup_dir, ignore_errors=True)

                updated = self.db.update_bot(bot_id, runtime=runtime, entrypoint=entrypoint, restart_count=0)
                assert updated is not None
                self._append_log(updated, f"Updated files from '{original_filename}' ({runtime}, entrypoint={entrypoint}).")
                return updated, notices
            except Exception:
                shutil.rmtree(staging_dir, ignore_errors=True)
                raise

    def _unpack_upload(self, uploaded_path: Path, original_filename: str, app_dir: Path) -> list[str]:
        notices: list[str] = []
        lower = original_filename.lower()
        if lower.endswith(".zip"):
            count = extract_zip_safely(
                uploaded_path,
                app_dir,
                max_files=self.config.max_archive_files,
                max_bytes=self.config.max_extract_bytes,
            )
            notices.append(f"Extracted {count} file(s) securely.")
        elif lower.endswith((".py", ".js", ".mjs", ".cjs")):
            dest_name = _safe_folder_name(original_filename)
            shutil.copy2(uploaded_path, app_dir / dest_name)
            notices.append(f"Saved script as {dest_name}.")
        else:
            raise ArchiveError("Unsupported file type. Upload a .py, .js, .mjs, .cjs, or .zip file.")
        return notices

    # ── Dependency Installation ─────────────────────────────────────────────────

    async def ensure_python_venv(self, bot: dict[str, Any]) -> Path:
        venv_dir = self.get_venv_dir(bot)
        venv_python = venv_dir / "bin" / "python"
        if venv_python.exists():
            return venv_python
        self._append_log(bot, "Creating isolated Python virtual environment...")
        await self._run_command_logged(
            bot,
            [self.config.python_executable, "-m", "venv", str(venv_dir)],
            cwd=Path(bot["work_dir"]),
            timeout=120,
        )
        if not venv_python.exists():
            raise ProcessError("Failed to create Python virtual environment.")
        return venv_python

    def has_dependency_manifest(self, bot: dict[str, Any]) -> bool:
        app_dir = self.get_app_dir(bot)
        if bot["runtime"] == "python":
            return (app_dir / "requirements.txt").is_file()
        return (app_dir / "package.json").is_file()

    async def install_dependencies(self, bot_id: str) -> tuple[bool, str]:
        """Install requirements.txt/package.json deps, or auto-detect imports for single-file scripts."""
        async with self._bot_lock(bot_id):
            bot = self.db.get_bot(bot_id)
            if not bot:
                return False, "Bot not found."
            if bot_id in self._active_installs:
                return False, "Dependency installation is already in progress."

            self._active_installs.add(bot_id)
            prev_status = bot["status"]
            self.db.update_bot(bot_id, status="installing")
            try:
                app_dir = self.get_app_dir(bot)
                installed_summary = "Dependencies installed successfully."
                if bot["runtime"] == "python":
                    venv_python = await self.ensure_python_venv(bot)
                    req_file = app_dir / "requirements.txt"
                    if req_file.is_file():
                        self._append_log(bot, "Installing Python dependencies from requirements.txt...")
                        code, out = await self._run_command_logged(
                            bot,
                            [
                                str(venv_python), "-m", "pip", "install",
                                "--no-input", "--disable-pip-version-check",
                                "-r", str(req_file),
                            ],
                            cwd=app_dir,
                            timeout=self.config.install_timeout_seconds,
                        )
                    else:
                        detected = await asyncio.to_thread(detect_python_packages, app_dir)
                        if not detected:
                            self._append_log(bot, "No requirements.txt or third-party imports found; venv ready.")
                            self.db.update_bot(bot_id, status="stopped" if prev_status == "installing" else prev_status)
                            return True, "No external Python packages detected. Venv ready."
                        self._append_log(bot, f"Auto-detected Python packages: {', '.join(detected)}")
                        code, out = await self._run_command_logged(
                            bot,
                            [
                                str(venv_python), "-m", "pip", "install",
                                "--no-input", "--disable-pip-version-check",
                                *detected,
                            ],
                            cwd=app_dir,
                            timeout=self.config.install_timeout_seconds,
                        )
                        installed_summary = f"Auto-installed: {', '.join(detected)}"
                else:
                    if not self.config.npm_executable:
                        raise ProcessError("npm is not installed on this server.")
                    pkg_file = app_dir / "package.json"
                    if pkg_file.is_file():
                        self._append_log(bot, "Installing Node.js dependencies via npm install...")
                        code, out = await self._run_command_logged(
                            bot,
                            [self.config.npm_executable, "install", "--no-audit", "--no-fund"],
                            cwd=app_dir,
                            timeout=self.config.install_timeout_seconds,
                        )
                    else:
                        detected_js = await asyncio.to_thread(detect_node_packages, app_dir)
                        if not detected_js:
                            self._append_log(bot, "No package.json or third-party requires found.")
                            self.db.update_bot(bot_id, status="stopped" if prev_status == "installing" else prev_status)
                            return True, "No external npm packages detected."
                        self._append_log(bot, f"Auto-detected npm packages: {', '.join(detected_js)}")
                        code, out = await self._run_command_logged(
                            bot,
                            [self.config.npm_executable, "install", "--no-audit", "--no-fund", "--no-save", *detected_js],
                            cwd=app_dir,
                            timeout=self.config.install_timeout_seconds,
                        )
                        installed_summary = f"Auto-installed: {', '.join(detected_js)}"

                if code == 0:
                    self._append_log(bot, installed_summary)
                    new_status = "running" if self.is_bot_alive(bot) else "stopped"
                    self.db.update_bot(bot_id, status=new_status)
                    return True, installed_summary

                self._append_log(bot, f"Dependency installation failed (exit code {code}).")
                self.db.update_bot(bot_id, status="error", last_exit_code=code)
                tail = out[-800:].strip()
                return False, f"Install failed (exit code {code}).\n{tail}"
            except asyncio.TimeoutError:
                self._append_log(bot, "Dependency installation timed out.")
                self.db.update_bot(bot_id, status="error")
                return False, f"Install timed out after {self.config.install_timeout_seconds}s."
            except Exception as exc:
                self._append_log(bot, f"Dependency installation error: {exc}")
                self.db.update_bot(bot_id, status="error")
                return False, str(exc)
            finally:
                self._active_installs.discard(bot_id)

    async def install_packages(self, bot_id: str, raw_specs: str) -> tuple[bool, str]:
        """Safely install one or more space/comma-separated pip or npm packages."""
        tokens = [t.strip() for t in re.split(r"[\s,]+", raw_specs.strip()) if t.strip()]
        valid = [t for t in tokens if not t.startswith("-") and PKG_SPEC_RE.match(t)]
        if not valid:
            return False, "No valid package names provided."
        valid = valid[:15]

        async with self._bot_lock(bot_id):
            bot = self.db.get_bot(bot_id)
            if not bot:
                return False, "Bot not found."
            if bot_id in self._active_installs:
                return False, "Another installation is already running."

            self._active_installs.add(bot_id)
            prev_status = bot["status"]
            self.db.update_bot(bot_id, status="installing")
            try:
                app_dir = self.get_app_dir(bot)
                if bot["runtime"] == "python":
                    venv_python = await self.ensure_python_venv(bot)
                    self._append_log(bot, f"Manual pip install: {', '.join(valid)}")
                    code, out = await self._run_command_logged(
                        bot,
                        [str(venv_python), "-m", "pip", "install", "--no-input", "--disable-pip-version-check", *valid],
                        cwd=app_dir,
                        timeout=self.config.install_timeout_seconds,
                    )
                else:
                    if not self.config.npm_executable:
                        raise ProcessError("npm is not installed on this server.")
                    self._append_log(bot, f"Manual npm install: {', '.join(valid)}")
                    code, out = await self._run_command_logged(
                        bot,
                        [self.config.npm_executable, "install", "--no-audit", "--no-fund", "--no-save", *valid],
                        cwd=app_dir,
                        timeout=self.config.install_timeout_seconds,
                    )
                if code == 0:
                    new_status = "running" if self.is_bot_alive(bot) else ("stopped" if prev_status in {"installing", "error"} else prev_status)
                    self.db.update_bot(bot_id, status=new_status)
                    return True, f"Installed: {', '.join(valid)}"
                self.db.update_bot(bot_id, status="error", last_exit_code=code)
                return False, f"Install failed (exit code {code}).\n{out[-600:].strip()}"
            except Exception as exc:
                self.db.update_bot(bot_id, status="error")
                return False, str(exc)
            finally:
                self._active_installs.discard(bot_id)

    async def _run_command_logged(
        self,
        bot: dict[str, Any],
        cmd: list[str],
        *,
        cwd: Path,
        timeout: int,
    ) -> tuple[int, str]:
        env = self._build_sanitized_env(bot)
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(cwd),
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,
        )
        try:
            stdout_bytes, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            self._kill_pid_group(proc.pid)
            await proc.wait()
            raise

        text = stdout_bytes.decode("utf-8", errors="replace")
        log_path = self.get_log_path(bot)
        self._rotate_log_if_needed(log_path)
        with open(log_path, "a", encoding="utf-8", errors="replace") as fh:
            fh.write(text)
            if text and not text.endswith("\n"):
                fh.write("\n")
        return int(proc.returncode or 0), text

    # ── Process Control ─────────────────────────────────────────────────────────

    def _get_verified_psutil_proc(self, bot: dict[str, Any]) -> psutil.Process | None:
        pid = bot.get("pid")
        if not pid:
            return None
        try:
            proc = psutil.Process(int(pid))
            if not proc.is_running() or proc.status() == psutil.STATUS_ZOMBIE:
                return None
            saved_ct = bot.get("pid_create_time")
            if saved_ct is not None and abs(proc.create_time() - float(saved_ct)) > 2.0:
                return None
            return proc
        except (psutil.NoSuchProcess, psutil.AccessDenied, ValueError, TypeError):
            return None

    def is_bot_alive(self, bot: dict[str, Any]) -> bool:
        bot_id = bot["id"]
        popen = self._procs.get(bot_id)
        if popen is not None:
            if popen.poll() is None:
                return True
            self._procs.pop(bot_id, None)
        return self._get_verified_psutil_proc(bot) is not None

    def get_bot_metrics(self, bot: dict[str, Any]) -> dict[str, Any]:
        proc = self._get_verified_psutil_proc(bot)
        if proc is None:
            return {"alive": False, "cpu_percent": 0.0, "memory_bytes": 0, "process_count": 0}
        try:
            procs = [proc] + proc.children(recursive=True)
            mem = 0
            cpu = 0.0
            for p in procs:
                try:
                    mem += int(p.memory_info().rss)
                    cpu += float(p.cpu_percent(interval=None))
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    continue
            return {
                "alive": True,
                "cpu_percent": cpu,
                "memory_bytes": mem,
                "process_count": len(procs),
            }
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            return {"alive": False, "cpu_percent": 0.0, "memory_bytes": 0, "process_count": 0}

    async def start_bot(self, bot_id: str, *, is_auto_restart: bool = False) -> tuple[bool, str]:
        async with self._bot_lock(bot_id):
            bot = self.db.get_bot(bot_id)
            if not bot:
                return False, "Bot not found."
            if bot_id in self._active_installs:
                return False, "Please wait for dependency installation to finish."
            if self.is_bot_alive(bot):
                return True, "Bot is already running."

            app_dir = self.get_app_dir(bot).resolve()
            entry_path = (app_dir / bot["entrypoint"]).resolve()
            if not entry_path.is_relative_to(app_dir) or not entry_path.is_file():
                self.db.update_bot(bot_id, status="error")
                return False, f"Entrypoint file not found: {bot['entrypoint']}"

            if bot["runtime"] == "python":
                python_bin = await self.ensure_python_venv(bot)
                cmd = [str(python_bin), "-u", str(entry_path)]
            else:
                if not self.config.node_executable:
                    self.db.update_bot(bot_id, status="error")
                    return False, "Node.js is not installed on this server."
                cmd = [self.config.node_executable, str(entry_path)]

            log_path = self.get_log_path(bot)
            self._rotate_log_if_needed(log_path)
            reason_tag = "AUTO-RESTART" if is_auto_restart else "START"
            self._append_log(bot, f"=== {reason_tag}: {' '.join(cmd)} ===")

            env = self._build_sanitized_env(bot)
            log_fh = open(log_path, "ab")
            try:
                proc = subprocess.Popen(
                    cmd,
                    cwd=str(app_dir),
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=log_fh,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
            except Exception as exc:
                log_fh.close()
                self.db.update_bot(bot_id, status="error", pid=None, pid_create_time=None)
                return False, f"Failed to launch process: {exc}"
            finally:
                # Child inherits the duplicated FD, so parent can close its copy immediately.
                if not log_fh.closed:
                    log_fh.close()

            create_time: float | None = None
            try:
                ps = psutil.Process(proc.pid)
                create_time = ps.create_time()
                ps.cpu_percent(interval=None)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass

            self._procs[bot_id] = proc
            self._started_monotonic[bot_id] = time.monotonic()

            fields: dict[str, Any] = {
                "status": "running",
                "pid": proc.pid,
                "pid_create_time": create_time,
                "last_started_at": utc_now(),
                "last_exit_code": None,
            }
            if not is_auto_restart:
                fields["restart_count"] = 0
            self.db.update_bot(bot_id, **fields)

            # Briefly check for immediate crashes (syntax errors, missing modules, bad token).
            await asyncio.sleep(0.5)
            exit_code = proc.poll()
            if exit_code is not None:
                self._procs.pop(bot_id, None)
                self._started_monotonic.pop(bot_id, None)
                self.db.update_bot(
                    bot_id,
                    status="crashed",
                    pid=None,
                    pid_create_time=None,
                    last_exit_code=exit_code,
                    last_stopped_at=utc_now(),
                )
                tail = self.read_log_tail(bot, lines=15).strip()
                return False, f"Process exited immediately (code {exit_code}).\n{tail[-500:]}"

            return True, f"Started successfully (PID {proc.pid})."

    async def stop_bot(self, bot_id: str, timeout: float = 8.0) -> tuple[bool, str]:
        async with self._bot_lock(bot_id):
            bot = self.db.get_bot(bot_id)
            if not bot:
                return False, "Bot not found."
            return await self._stop_bot_unlocked(bot, timeout=timeout)

    async def _stop_bot_unlocked(self, bot: dict[str, Any], timeout: float = 8.0) -> tuple[bool, str]:
        bot_id = bot["id"]
        popen = self._procs.pop(bot_id, None)
        self._started_monotonic.pop(bot_id, None)
        ps_proc = self._get_verified_psutil_proc(bot)

        pid_to_kill: int | None = None
        if popen is not None and popen.poll() is None:
            pid_to_kill = popen.pid
        elif ps_proc is not None:
            pid_to_kill = ps_proc.pid

        if pid_to_kill is not None:
            await asyncio.to_thread(self._terminate_process_group, pid_to_kill, timeout)
            self._append_log(bot, f"=== STOPPED (PID {pid_to_kill}) ===")

        if popen is not None:
            try:
                popen.wait(timeout=0.5)
            except Exception:
                pass

        self.db.update_bot(
            bot_id,
            status="stopped",
            pid=None,
            pid_create_time=None,
            last_stopped_at=utc_now(),
            restart_count=0,
        )
        return True, "Bot stopped."

    async def restart_bot(self, bot_id: str) -> tuple[bool, str]:
        await self.stop_bot(bot_id)
        return await self.start_bot(bot_id)

    async def delete_bot(self, bot_id: str) -> tuple[bool, str]:
        async with self._bot_lock(bot_id):
            bot = self.db.get_bot(bot_id)
            if not bot:
                return False, "Bot not found."
            await self._stop_bot_unlocked(bot)
            work_dir = Path(bot["work_dir"]).resolve()
            bots_root = self.config.bots_dir.resolve()
            if work_dir.is_relative_to(bots_root) and work_dir != bots_root:
                await asyncio.to_thread(shutil.rmtree, work_dir, True)
            self.db.delete_bot(bot_id)
            return True, f"Deleted '{bot['name']}'."

    @staticmethod
    def _kill_pid_group(pid: int) -> None:
        try:
            pgid = os.getpgid(pid)
            os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except PermissionError:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        except OSError:
            pass

    @classmethod
    def _terminate_process_group(cls, pid: int, timeout: float = 8.0) -> None:
        try:
            pgid = os.getpgid(pid)
            os.killpg(pgid, signal.SIGTERM)
        except ProcessLookupError:
            return
        except OSError:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                return

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not psutil.pid_exists(pid):
                return
            try:
                proc = psutil.Process(pid)
                if proc.status() == psutil.STATUS_ZOMBIE:
                    break
            except psutil.NoSuchProcess:
                return
            time.sleep(0.2)
        cls._kill_pid_group(pid)

    async def stop_all_running(self) -> None:
        running = self.db.list_bots_by_statuses(("running",))
        for bot in running:
            try:
                await self.stop_bot(bot["id"], timeout=5.0)
            except Exception as exc:
                logger.warning("Error stopping bot %s on shutdown: %s", bot["id"], exc)

    # ── Watchdog & Recovery ─────────────────────────────────────────────────────

    async def reconcile_on_startup(self) -> tuple[int, int]:
        """Re-adopt still-running bots after host restart and clear stale installing states."""
        adopted = 0
        marked_stopped = 0
        for bot in self.db.list_bots_by_statuses(("running", "installing")):
            if bot["status"] == "installing":
                self.db.update_bot(bot["id"], status="error", pid=None, pid_create_time=None)
                marked_stopped += 1
                continue
            if self.is_bot_alive(bot):
                adopted += 1
                self._started_monotonic[bot["id"]] = time.monotonic()
            else:
                self.db.update_bot(
                    bot["id"],
                    status="crashed",
                    pid=None,
                    pid_create_time=None,
                    last_stopped_at=utc_now(),
                )
                marked_stopped += 1
        return adopted, marked_stopped

    async def watchdog_tick(self, notify: NotifyCallback | None = None) -> None:
        """Detect crashed bots, enforce RAM cap, and perform auto-restarts with retry cap."""
        max_ram_bytes = self.db.get_int_setting("max_bot_ram_mb", self.config.max_bot_ram_mb) * 1024 * 1024
        max_retries = self.config.auto_restart_max_retries
        running_bots = self.db.list_bots_by_statuses(("running",))

        for bot in running_bots:
            bot_id = bot["id"]
            if bot_id in self._active_installs:
                continue

            popen = self._procs.get(bot_id)
            if self.is_bot_alive(bot):
                # Reset restart counter if healthy for 5+ minutes.
                started_mono = self._started_monotonic.get(bot_id)
                if started_mono and (time.monotonic() - started_mono) >= 300 and int(bot.get("restart_count", 0)) > 0:
                    self.db.update_bot(bot_id, restart_count=0)

                metrics = self.get_bot_metrics(bot)
                if max_ram_bytes > 0 and metrics["memory_bytes"] > max_ram_bytes:
                    mb_used = metrics["memory_bytes"] / (1024 * 1024)
                    mb_limit = max_ram_bytes / (1024 * 1024)
                    self._append_log(
                        bot,
                        f"=== KILLED: RAM limit exceeded ({mb_used:.1f} MB > {mb_limit:.0f} MB) ===",
                    )
                    await self.stop_bot(bot_id)
                    self.db.update_bot(bot_id, status="crashed", last_stopped_at=utc_now())
                    if notify:
                        import html as _html

                        safe_name = _html.escape(str(bot["name"]))
                        await notify(
                            int(bot["user_id"]),
                            "<h3>⚠️ ʀᴀᴍ ʟɪᴍɪᴛ ᴇxᴄᴇᴇᴅᴇᴅ</h3><hr/>"
                            "<table bordered striped compact>"
                            "<tr><th>ꜰɪᴇʟᴅ</th><th>ᴠᴀʟᴜᴇ</th></tr>"
                            f"<tr><td><b>ʙᴏᴛ</b></td><td>{safe_name} (<code>{bot_id}</code>)</td></tr>"
                            f"<tr><td><b>ᴜsᴀɢᴇ</b></td><td><code>{mb_used:.1f} / {mb_limit:.0f} MB</code></td></tr>"
                            "</table>"
                            "<aside>ᴘʀᴏᴄᴇss sᴛᴏᴘᴘᴇᴅ ᴛᴏ ᴘʀᴏᴛᴇᴄᴛ sᴇʀᴠᴇʀ sᴛᴀʙɪʟɪᴛʏ.</aside>",
                            bot_id,
                        )
                continue

            # Process exited unexpectedly!
            exit_code: int | None = None
            if popen is not None:
                exit_code = popen.poll()
                self._procs.pop(bot_id, None)
            self._started_monotonic.pop(bot_id, None)

            retries = int(bot.get("restart_count", 0))
            self.db.update_bot(
                bot_id,
                status="crashed",
                pid=None,
                pid_create_time=None,
                last_exit_code=exit_code,
                last_stopped_at=utc_now(),
            )
            self._append_log(bot, f"=== CRASHED (exit code {exit_code}) ===")

            if bot.get("auto_restart") and max_retries > 0 and retries < max_retries:
                new_retry = retries + 1
                self.db.update_bot(bot_id, restart_count=new_retry)
                ok, msg = await self.start_bot(bot_id, is_auto_restart=True)
                if notify:
                    import html as _html

                    safe_name = _html.escape(str(bot["name"]))
                    title = "🔁 ʙᴏᴛ ᴀᴜᴛᴏ-ʀᴇsᴛᴀʀᴛᴇᴅ" if ok else "💥 ᴀᴜᴛᴏ-ʀᴇsᴛᴀʀᴛ ꜰᴀɪʟᴇᴅ"
                    note = "" if ok else "<aside>ᴄʜᴇᴄᴋ ʟᴏɢs ꜰᴏʀ ᴄʀᴀsʜ ᴅᴇᴛᴀɪʟs.</aside>"
                    await notify(
                        int(bot["user_id"]),
                        f"<h3>{title}</h3><hr/>"
                        "<table bordered striped compact>"
                        "<tr><th>ꜰɪᴇʟᴅ</th><th>ᴠᴀʟᴜᴇ</th></tr>"
                        f"<tr><td><b>ʙᴏᴛ</b></td><td>{safe_name} (<code>{bot_id}</code>)</td></tr>"
                        f"<tr><td><b>ᴀᴛᴛᴇᴍᴘᴛ</b></td><td><code>{new_retry}/{max_retries}</code></td></tr>"
                        f"<tr><td><b>ᴘʀᴇᴠ ᴇxɪᴛ</b></td><td><code>{exit_code}</code></td></tr>"
                        "</table>"
                        f"{note}",
                        bot_id,
                    )
            elif notify:
                import html as _html

                safe_name = _html.escape(str(bot["name"]))
                extra = (
                    f"<aside>ᴀᴜᴛᴏ-ʀᴇsᴛᴀʀᴛ ᴘᴀᴜsᴇᴅ ᴀꜰᴛᴇʀ {retries} ᴀᴛᴛᴇᴍᴘᴛs.</aside>"
                    if bot.get("auto_restart") and max_retries > 0
                    else ""
                )
                await notify(
                    int(bot["user_id"]),
                    "<h3>💥 ʙᴏᴛ ᴄʀᴀsʜᴇᴅ</h3><hr/>"
                    "<table bordered striped compact>"
                    "<tr><th>ꜰɪᴇʟᴅ</th><th>ᴠᴀʟᴜᴇ</th></tr>"
                    f"<tr><td><b>ʙᴏᴛ</b></td><td>{safe_name} (<code>{bot_id}</code>)</td></tr>"
                    f"<tr><td><b>ᴇxɪᴛ ᴄᴏᴅᴇ</b></td><td><code>{exit_code}</code></td></tr>"
                    "</table>"
                    f"{extra}",
                    bot_id,
                )

    def get_system_stats(self) -> dict[str, Any]:
        vm = psutil.virtual_memory()
        disk = psutil.disk_usage(str(self.config.data_dir))
        return {
            "cpu_percent": float(psutil.cpu_percent(interval=None)),
            "ram_used": int(vm.used),
            "ram_total": int(vm.total),
            "ram_percent": float(vm.percent),
            "disk_used": int(disk.used),
            "disk_total": int(disk.total),
            "disk_percent": float(disk.percent),
            "uptime_seconds": max(0.0, time.monotonic() - self.started_at),
            "python_version": platform.python_version(),
            "node_version": self._node_version,
        }
