from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping
from zoneinfo import ZoneInfo

import yaml

USERNAME_RE = re.compile(r"^[A-Za-z0-9_.]{2,24}$")
VALID_FORMATS = ("mp4", "mkv", "ts")
VALID_MODES = ("bot_api", "mtproto")
MAX_RUNTIME_HARD_CAP = 21_000  # 5h50m: leaves margin below GitHub's 6h job limit


class ConfigError(ValueError):
    """Raised for invalid configuration."""


@dataclass(frozen=True)
class TelegramConfig:
    chat_id: str = ""
    mode: str = "bot_api"
    notify_start: bool = True
    notify_errors: bool = True
    max_retries: int = 5


@dataclass(frozen=True)
class RecordingConfig:
    quality: str = "best"
    segment_duration: int = 3600
    format: str = "mp4"
    max_runtime: int = 20_700
    poll_interval: int = 20
    offline_grace_checks: int = 3
    max_restarts: int = 5
    timezone: str = "UTC"


@dataclass(frozen=True)
class Config:
    accounts: tuple[str, ...]
    telegram: TelegramConfig
    recording: RecordingConfig
    work_dir: Path
    state_dir: Path


@dataclass(frozen=True)
class Secrets:
    bot_token: str = ""
    api_id: int | None = None
    api_hash: str = ""
    session: str = ""
    proxy: str = ""
    tiktok_sessionid: str = ""

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Secrets":
        env = os.environ if env is None else env
        raw_id = (env.get("TELEGRAM_API_ID") or "").strip()
        if raw_id and not raw_id.isdigit():
            raise ConfigError("TELEGRAM_API_ID must be a number")
        return cls(
            bot_token=(env.get("TELEGRAM_BOT_TOKEN") or "").strip(),
            api_id=int(raw_id) if raw_id else None,
            api_hash=(env.get("TELEGRAM_API_HASH") or "").strip(),
            session=(env.get("TELEGRAM_SESSION_STRING") or "").strip(),
            proxy=(env.get("TIKTOK_PROXY") or "").strip(),
            tiktok_sessionid=(env.get("TIKTOK_SESSIONID") or "").strip(),
        )

    def sensitive_values(self) -> list[str]:
        return [v for v in (self.bot_token, self.api_hash, self.session, self.proxy, self.tiktok_sessionid) if v]


def _int(section: Mapping[str, Any], key: str, default: int, lo: int, hi: int) -> int:
    value = section.get(key, default)
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise ConfigError(f"recording.{key} must be an integer, got {value!r}") from None
    if not lo <= number <= hi:
        raise ConfigError(f"recording.{key} must be between {lo} and {hi}, got {number}")
    return number


def _parse_accounts(raw: Any) -> tuple[str, ...]:
    if not isinstance(raw, list) or not raw:
        raise ConfigError("'accounts' must be a non-empty list")
    seen: dict[str, None] = {}
    for item in raw:
        name = item.get("username") if isinstance(item, dict) else item
        if not isinstance(name, str):
            raise ConfigError(f"Invalid account entry: {item!r}")
        name = name.strip().lstrip("@")
        if not USERNAME_RE.match(name):
            raise ConfigError(f"Invalid TikTok username: {name!r}")
        seen[name.lower()] = None
    return tuple(seen)


def load_config(path: str | Path, env: Mapping[str, str] | None = None) -> Config:
    env = os.environ if env is None else env
    p = Path(path)
    if not p.is_file():
        raise ConfigError(f"Config file not found: {p} (copy config.example.yaml to config.yaml)")
    try:
        raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"Invalid YAML in {p}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError("Config root must be a mapping")

    accounts = _parse_accounts(raw.get("accounts"))

    tg = raw.get("telegram") or {}
    chat_id = str(env.get("TELEGRAM_CHAT_ID") or tg.get("chat_id") or "").strip()
    if chat_id == "YOUR_TELEGRAM_CHAT_ID":
        chat_id = ""
    mode = str(tg.get("mode", "bot_api"))
    if mode not in VALID_MODES:
        raise ConfigError(f"telegram.mode must be one of {VALID_MODES}")
    telegram = TelegramConfig(
        chat_id=chat_id,
        mode=mode,
        notify_start=bool(tg.get("notify_start", True)),
        notify_errors=bool(tg.get("notify_errors", True)),
        max_retries=max(1, min(int(tg.get("max_retries", 5)), 10)),
    )

    rec = raw.get("recording") or {}
    fmt = str(rec.get("format", "mp4")).lower()
    if fmt not in VALID_FORMATS:
        raise ConfigError(f"recording.format must be one of {VALID_FORMATS}")
    tz = str(rec.get("timezone", "UTC"))
    try:
        ZoneInfo(tz)
    except Exception:
        raise ConfigError(f"Unknown timezone: {tz!r}") from None
    recording = RecordingConfig(
        quality=str(rec.get("quality", "best")).lower(),
        segment_duration=_int(rec, "segment_duration", 3600, 60, 6 * 3600),
        format=fmt,
        max_runtime=_int(rec, "max_runtime", 20_700, 600, MAX_RUNTIME_HARD_CAP),
        poll_interval=_int(rec, "poll_interval", 20, 5, 600),
        offline_grace_checks=_int(rec, "offline_grace_checks", 3, 1, 20),
        max_restarts=_int(rec, "max_restarts", 5, 1, 50),
        timezone=tz,
    )

    return Config(
        accounts=accounts,
        telegram=telegram,
        recording=recording,
        work_dir=Path(env.get("WORK_DIR") or "work"),
        state_dir=Path(env.get("STATE_DIR") or "state"),
    )
