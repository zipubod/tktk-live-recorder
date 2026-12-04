"""LIVE detection and stream-URL resolution.

Strategy 1 (primary): TikTok's public web endpoints (the same ones the website uses).
Strategy 2 (fallback): yt-dlp's TikTok LIVE extractor.

Both are unofficial and can break without notice; GitHub-hosted runners also use
datacenter IPs that TikTok sometimes blocks. Set TIKTOK_PROXY if you hit that.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Any

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from .config import Secrets

log = logging.getLogger(__name__)

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
ROOM_API = "https://www.tiktok.com/api-live/user/room/"
ROOM_INFO_API = "https://webcast.tiktok.com/webcast/room/info/"
LIVE_STATUS = 2  # webcast room status: 2 = live, 4 = ended
OFFLINE_HINTS = ("not currently live", "is offline", "not live", "isn't live", "user is not")

# Lower rank = better quality.
NAME_RANK = {"origin": 0, "uhd": 1, "full_hd1": 2, "hd1": 3, "hd": 3.5, "sd2": 4, "sd": 4.5, "sd1": 5, "ld": 6}


class LiveCheckError(RuntimeError):
    """The LIVE status could not be determined (network, block, API change)."""


@dataclass(frozen=True)
class Stream:
    name: str
    url: str
    rank: float


@dataclass(frozen=True)
class LiveInfo:
    username: str
    is_live: bool
    room_id: str | None = None
    title: str | None = None
    streams: tuple[Stream, ...] = ()


def make_session(secrets: Secrets) -> requests.Session:
    session = requests.Session()
    retry = Retry(total=3, backoff_factor=1.0, status_forcelist=(429, 500, 502, 503, 504), allowed_methods=("GET",))
    session.mount("https://", HTTPAdapter(max_retries=retry))
    session.headers.update({"User-Agent": UA, "Referer": "https://www.tiktok.com/", "Accept": "application/json"})
    if secrets.tiktok_sessionid:
        session.cookies.set("sessionid", secrets.tiktok_sessionid, domain=".tiktok.com")
    if secrets.proxy:
        session.proxies.update({"http": secrets.proxy, "https": secrets.proxy})
    return session


def parse_room_id(payload: dict[str, Any]) -> tuple[str | None, int | None]:
    data = payload.get("data") if isinstance(payload, dict) else None
    user = data.get("user") if isinstance(data, dict) else None
    user = user if isinstance(user, dict) else {}
    room_id = str(user.get("roomId") or "")
    status = user.get("status")
    return (None if room_id in ("", "0") else room_id), status if isinstance(status, int) else None


def parse_streams(stream_url: dict[str, Any]) -> tuple[Stream, ...]:
    """Extract playable URLs from a webcast 'stream_url' object, best first."""
    found: dict[str, str] = {}

    sdk = ((stream_url.get("live_core_sdk_data") or {}).get("pull_data") or {}).get("stream_data")
    if isinstance(sdk, str):
        try:
            for quality, variants in (json.loads(sdk).get("data") or {}).items():
                main = (variants or {}).get("main") or {}
                url = main.get("flv") or main.get("hls")
                if url:
                    found[quality] = url
        except (json.JSONDecodeError, AttributeError):
            log.debug("stream_data was not valid JSON")

    for quality, url in (stream_url.get("flv_pull_url") or {}).items():
        if url:
            found.setdefault(quality, url)

    if not found:  # HLS only as a last resort
        for quality, url in (stream_url.get("hls_pull_url_map") or {}).items():
            if url:
                found[f"hls_{quality}"] = url

    streams = [Stream(name, url, NAME_RANK.get(name.lower(), 50)) for name, url in found.items()]
    return tuple(sorted(streams, key=lambda s: s.rank))


def pick_stream(streams: tuple[Stream, ...], quality: str) -> Stream | None:
    if not streams:
        return None
    if quality != "best":
        for stream in streams:
            if stream.name.lower() == quality.lower():
                return stream
        log.warning("Quality %r not available (have: %s); using best", quality, [s.name for s in streams])
    return min(streams, key=lambda s: s.rank)


def _fetch_direct(username: str, session: requests.Session) -> LiveInfo:
    try:
        r = session.get(ROOM_API, params={"aid": 1988, "uniqueId": username, "sourceType": 54}, timeout=(10, 20))
        r.raise_for_status()
        room_id, status = parse_room_id(r.json())
        if room_id is None or (status is not None and status != LIVE_STATUS):
            return LiveInfo(username, False)

        r = session.get(ROOM_INFO_API, params={"aid": 1988, "room_id": room_id}, timeout=(10, 20))
        r.raise_for_status()
        data = r.json().get("data") or {}
    except (requests.RequestException, ValueError) as exc:
        raise LiveCheckError(f"direct API failed: {exc}") from exc

    if data.get("status") != LIVE_STATUS:
        return LiveInfo(username, False, room_id)
    streams = parse_streams(data.get("stream_url") or {})
    if not streams:
        raise LiveCheckError("account is live but no stream URLs were returned (age-restricted? set TIKTOK_SESSIONID)")
    return LiveInfo(username, True, room_id, data.get("title"), streams)


def _fetch_ytdlp(username: str, secrets: Secrets) -> LiveInfo:
    try:
        import yt_dlp
    except ImportError as exc:  # pragma: no cover
        raise LiveCheckError("yt-dlp is not installed") from exc

    opts: dict[str, Any] = {"quiet": True, "no_warnings": True, "skip_download": True, "socket_timeout": 20}
    if secrets.proxy:
        opts["proxy"] = secrets.proxy
    if secrets.tiktok_sessionid:
        opts["http_headers"] = {"Cookie": f"sessionid={secrets.tiktok_sessionid}"}
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(f"https://www.tiktok.com/@{username}/live", download=False)
    except Exception as exc:  # yt-dlp raises several exception types
        if any(hint in str(exc).lower() for hint in OFFLINE_HINTS):
            return LiveInfo(username, False)
        raise LiveCheckError(f"yt-dlp failed: {exc}") from exc

    streams: list[Stream] = []
    for i, fmt in enumerate(info.get("formats") or []):
        url = fmt.get("url")
        if url:
            score = (fmt.get("height") or 0) * 10_000 + (fmt.get("tbr") or 0)
            streams.append(Stream(str(fmt.get("format_id") or f"fmt{i}"), url, -float(score)))
    if not streams and info.get("url"):
        streams.append(Stream("best", info["url"], 0))
    if not streams:
        raise LiveCheckError("yt-dlp returned no playable formats")
    streams.sort(key=lambda s: s.rank)
    return LiveInfo(username, True, str(info.get("id") or ""), info.get("title"), tuple(streams))


def get_live_info(username: str, secrets: Secrets, session: requests.Session | None = None) -> LiveInfo:
    session = session or make_session(secrets)
    errors: list[str] = []
    try:
        return _fetch_direct(username, session)
    except LiveCheckError as exc:
        errors.append(str(exc))
        log.debug("@%s: %s; trying yt-dlp", username, exc)
    try:
        return _fetch_ytdlp(username, secrets)
    except LiveCheckError as exc:
        errors.append(str(exc))
    raise LiveCheckError(f"@{username}: " + " | ".join(errors))
