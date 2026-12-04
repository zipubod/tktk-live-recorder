"""Telegram delivery.

bot_api : plain Bot API over HTTPS. Hard limit ~50 MB per upload -> files are auto-split.
mtproto : Telethon (MTProto). Uploads up to ~2 GB per file. Needs api_id/api_hash from
          https://my.telegram.org plus either the bot token or a user StringSession.
"""
from __future__ import annotations

import asyncio
import logging
import re
import threading
import time
from pathlib import Path
from typing import Any, Protocol

import requests

from .config import Config, ConfigError, Secrets
from .logging_setup import redact
from .media import MediaInfo

log = logging.getLogger(__name__)
API = "https://api.telegram.org"


class TelegramError(RuntimeError):
    def __init__(self, message: str, permanent: bool = False):
        super().__init__(message)
        self.permanent = permanent


class Uploader(Protocol):
    name: str
    max_bytes: int

    def send_message(self, text: str) -> None: ...
    def send_video(self, path: Path, caption: str, media: MediaInfo) -> None: ...


class BotApiUploader:
    name = "bot_api"
    max_bytes = 48_000_000  # Telegram's limit is 50 MB; keep headroom

    def __init__(self, token: str, chat_id: str, retries: int = 5, session: Any | None = None):
        self._token, self._chat_id, self._retries = token, chat_id, retries
        self._session = session or requests.Session()

    def _redact(self, text: str) -> str:
        return redact(text, [self._token])

    def _call(self, method: str, data: dict[str, Any], file_path: Path | None = None) -> Any:
        url = f"{API}/bot{self._token}/{method}"
        last: TelegramError | None = None
        for attempt in range(1, self._retries + 1):
            delay = min(2**attempt, 60)
            try:
                if file_path is not None:
                    with open(file_path, "rb") as fh:
                        resp = self._session.post(url, data=data, files={"video": (file_path.name, fh)}, timeout=(15, 900))
                else:
                    resp = self._session.post(url, data=data, timeout=(15, 60))
            except requests.RequestException as exc:
                last = TelegramError(self._redact(f"network error: {exc}"))
            else:
                try:
                    body = resp.json()
                except ValueError:
                    body = {}
                if resp.ok and body.get("ok"):
                    return body.get("result")
                desc = self._redact(str(body.get("description") or getattr(resp, "text", "")[:200]))
                if resp.status_code == 429:
                    delay = int((body.get("parameters") or {}).get("retry_after", 5)) + 1
                    last = TelegramError(f"rate limited: {desc}")
                elif resp.status_code >= 500:
                    last = TelegramError(f"server error {resp.status_code}: {desc}")
                else:
                    raise TelegramError(f"Telegram rejected the request ({resp.status_code}): {desc}", permanent=True)
            log.warning("Telegram %s attempt %d/%d failed: %s", method, attempt, self._retries, last)
            if attempt < self._retries:
                time.sleep(delay)
        assert last is not None
        raise last

    def send_message(self, text: str) -> None:
        self._call("sendMessage", {"chat_id": self._chat_id, "text": text[:4000], "disable_web_page_preview": "true"})

    def send_video(self, path: Path, caption: str, media: MediaInfo) -> None:
        data = {
            "chat_id": self._chat_id,
            "caption": caption[:1024],
            "supports_streaming": "true",
            "duration": int(media.duration),
            "width": media.width,
            "height": media.height,
        }
        self._call("sendVideo", data, file_path=path)


class MTProtoUploader:
    name = "mtproto"
    max_bytes = 1_900_000_000  # Telegram allows ~2 GB (4 GB Premium accounts); keep headroom

    def __init__(self, chat_id: str, secrets: Secrets, retries: int = 5):
        if secrets.api_id is None or not secrets.api_hash:
            raise ConfigError("mtproto mode needs TELEGRAM_API_ID and TELEGRAM_API_HASH")
        if not secrets.session and not secrets.bot_token:
            raise ConfigError("mtproto mode needs TELEGRAM_SESSION_STRING or TELEGRAM_BOT_TOKEN")
        from telethon import TelegramClient
        from telethon.sessions import StringSession

        self._chat_id, self._retries = chat_id, retries
        self._lock = threading.Lock()  # one thread at a time may drive the event loop
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        self._client = TelegramClient(StringSession(secrets.session), secrets.api_id, secrets.api_hash)
        if secrets.session:
            self._loop.run_until_complete(self._client.connect())
            if not self._loop.run_until_complete(self._client.is_user_authorized()):
                raise TelegramError("TELEGRAM_SESSION_STRING is not authorized; regenerate it", permanent=True)
        else:
            self._loop.run_until_complete(self._client.start(bot_token=secrets.bot_token))
        self._entity: Any = None

    async def _resolve(self) -> Any:
        if self._entity is not None:
            return self._entity
        target: Any = int(self._chat_id) if re.fullmatch(r"-?\d+", self._chat_id) else self._chat_id
        try:
            self._entity = await self._client.get_entity(target)
        except ValueError:
            try:
                await self._client.get_dialogs()  # user sessions can populate the entity cache
                self._entity = await self._client.get_entity(target)
            except Exception as exc:
                raise TelegramError(
                    f"Cannot resolve chat {self._chat_id!r} over MTProto ({exc}). Bot sessions cannot resolve private "
                    "channel IDs: use a public @channel_name or a user StringSession.",
                    permanent=True,
                ) from exc
        return self._entity

    def _run(self, make_coro: Any) -> None:
        from telethon.errors import FloodWaitError

        last: Exception | None = None
        with self._lock:
            for attempt in range(1, self._retries + 1):
                try:
                    self._loop.run_until_complete(make_coro())
                    return
                except FloodWaitError as exc:
                    last, delay = exc, exc.seconds + 1
                except TelegramError:
                    raise
                except Exception as exc:
                    last, delay = exc, min(2**attempt, 60)
                log.warning("MTProto attempt %d/%d failed: %s", attempt, self._retries, last)
                if attempt < self._retries:
                    time.sleep(delay)
        raise TelegramError(f"MTProto upload failed: {last}")

    def send_message(self, text: str) -> None:
        async def go() -> None:
            await self._client.send_message(await self._resolve(), text[:4000], link_preview=False)

        self._run(go)

    def send_video(self, path: Path, caption: str, media: MediaInfo) -> None:
        from telethon.tl.types import DocumentAttributeVideo

        async def go() -> None:
            await self._client.send_file(
                await self._resolve(),
                str(path),
                caption=caption[:1024],
                supports_streaming=True,
                attributes=[DocumentAttributeVideo(duration=int(media.duration), w=media.width, h=media.height, supports_streaming=True)],
            )

        self._run(go)


def build_uploader(cfg: Config, secrets: Secrets) -> Uploader:
    if not cfg.telegram.chat_id:
        raise ConfigError("No chat id: set the TELEGRAM_CHAT_ID secret (or telegram.chat_id in config.yaml)")
    if cfg.telegram.mode == "mtproto":
        return MTProtoUploader(cfg.telegram.chat_id, secrets, cfg.telegram.max_retries)
    if not secrets.bot_token:
        raise ConfigError("TELEGRAM_BOT_TOKEN is not set")
    return BotApiUploader(secrets.bot_token, cfg.telegram.chat_id, cfg.telegram.max_retries)
