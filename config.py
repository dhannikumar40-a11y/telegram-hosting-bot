"""Configuration loader for the Telegram Hosting Bot."""

from __future__ import annotations

import os
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


def _parse_int(name: str, default: int, minimum: int = 1) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"Environment variable {name} must be an integer, got {raw!r}") from exc
    return max(value, minimum)


def _parse_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def _parse_admin_ids(raw: str) -> frozenset[int]:
    ids: set[int] = set()
    for part in raw.replace(";", ",").split(","):
        token = part.strip()
        if not token:
            continue
        try:
            ids.add(int(token))
        except ValueError as exc:
            raise ValueError(f"Invalid ADMIN_IDS entry: {token!r}") from exc
    return frozenset(ids)


@dataclass(frozen=True)
class Config:
    bot_token: str
    admin_ids: frozenset[int]
    base_dir: Path
    data_dir: Path
    bots_dir: Path
    tmp_dir: Path
    db_path: Path
    force_join_channel: str
    force_join_invite_url: str
    default_user_slots: int
    max_upload_mb: int
    max_extract_mb: int
    max_archive_files: int
    max_bot_ram_mb: int
    install_timeout_seconds: int
    auto_restart_max_retries: int
    watchdog_interval_seconds: int
    log_max_bytes: int
    stop_bots_on_shutdown: bool
    support_contact: str
    python_executable: str
    node_executable: str | None
    npm_executable: str | None

    @property
    def max_upload_bytes(self) -> int:
        return self.max_upload_mb * 1024 * 1024

    @property
    def max_extract_bytes(self) -> int:
        return self.max_extract_mb * 1024 * 1024

    @classmethod
    def from_env(cls, env_file: Path | None = None, require_token: bool = True) -> "Config":
        base_dir = Path(__file__).resolve().parent
        load_dotenv(env_file or base_dir / ".env")

        bot_token = os.getenv("BOT_TOKEN", "").strip()
        if require_token and (not bot_token or bot_token == "your_telegram_bot_token_here"):
            raise ValueError("BOT_TOKEN is missing or still set to placeholder in .env")

        admin_ids = _parse_admin_ids(os.getenv("ADMIN_IDS", ""))
        if require_token and not admin_ids:
            raise ValueError("ADMIN_IDS must contain at least one numeric Telegram user ID")

        data_dir_raw = Path(os.getenv("DATA_DIR", "./data").strip() or "./data")
        data_dir = data_dir_raw if data_dir_raw.is_absolute() else (base_dir / data_dir_raw)

        db_path_raw = Path(os.getenv("DB_PATH", str(data_dir / "hosting_bot.db")).strip())
        db_path = db_path_raw if db_path_raw.is_absolute() else (base_dir / db_path_raw)

        bots_dir = data_dir / "bots"
        tmp_dir = data_dir / "tmp"
        for folder in (data_dir, bots_dir, tmp_dir, db_path.parent):
            folder.mkdir(parents=True, exist_ok=True)

        # Prefer system python3 for creating hosted app virtualenvs so they stay independent of the host bot venv.
        python_exe = shutil.which("python3") or sys.executable
        node_exe = shutil.which("node")
        npm_exe = shutil.which("npm")

        return cls(
            bot_token=bot_token,
            admin_ids=admin_ids,
            base_dir=base_dir,
            data_dir=data_dir.resolve(),
            bots_dir=bots_dir.resolve(),
            tmp_dir=tmp_dir.resolve(),
            db_path=db_path.resolve(),
            force_join_channel=os.getenv("FORCE_JOIN_CHANNEL", "").strip(),
            force_join_invite_url=os.getenv("FORCE_JOIN_INVITE_URL", "").strip(),
            default_user_slots=_parse_int("DEFAULT_USER_SLOTS", 2, minimum=1),
            max_upload_mb=_parse_int("MAX_UPLOAD_MB", 20, minimum=1),
            max_extract_mb=_parse_int("MAX_EXTRACT_MB", 150, minimum=10),
            max_archive_files=_parse_int("MAX_ARCHIVE_FILES", 1000, minimum=10),
            max_bot_ram_mb=_parse_int("MAX_BOT_RAM_MB", 512, minimum=64),
            install_timeout_seconds=_parse_int("INSTALL_TIMEOUT_SECONDS", 300, minimum=30),
            auto_restart_max_retries=_parse_int("AUTO_RESTART_MAX_RETRIES", 5, minimum=0),
            watchdog_interval_seconds=_parse_int("WATCHDOG_INTERVAL_SECONDS", 15, minimum=5),
            log_max_bytes=_parse_int("LOG_MAX_BYTES", 5 * 1024 * 1024, minimum=65536),
            stop_bots_on_shutdown=_parse_bool("STOP_BOTS_ON_SHUTDOWN", False),
            support_contact=os.getenv("SUPPORT_CONTACT", "").strip(),
            python_executable=python_exe,
            node_executable=node_exe,
            npm_executable=npm_exe,
        )
