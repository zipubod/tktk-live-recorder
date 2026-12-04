"""Recording engine: ffmpeg -> closed segments -> remux -> (split) -> Telegram, while the stream is still running."""
from __future__ import annotations

import logging
import re
import shutil
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .config import Config, Secrets
from .media import MediaError, MediaInfo, probe, remux, split_by_size
from .state import StateStore
from .telegram import Uploader
from .tiktok import UA, LiveCheckError, get_live_info, pick_stream
from .util import format_duration, run_url

log = logging.getLogger(__name__)
MIN_SEGMENT_BYTES = 20_000
SEG_RE = re.compile(r"seg_(\d+)\.ts$")


@dataclass
class RecordOutcome:
    username: str
    room_id: str | None = None
    was_live: bool = False
    stream_ended: bool = False
    continue_needed: bool = False
    uploaded: int = 0
    failed: int = 0
    error: str | None = None


def build_caption(username: str, start: datetime, duration: float, part: int, sub: tuple[int, int] | None = None) -> str:
    lines = [
        f"🔴 TikTok LIVE — @{username}",
        f"📅 {start:%Y-%m-%d %H:%M:%S %Z}",
        f"⏱ {format_duration(duration)}",
        f"🎞 Part {part}" + (f" ({sub[0]}/{sub[1]})" if sub else ""),
    ]
    return "\n".join(lines)


class Recorder:
    def __init__(self, cfg: Config, secrets: Secrets, username: str, uploader: Uploader, state: StateStore):
        self.cfg, self.secrets, self.username = cfg, secrets, username.lower()
        self.uploader, self.state_store = uploader, state
        self.rc = cfg.recording
        self.tz = ZoneInfo(self.rc.timezone)
        self.work = cfg.work_dir / self.username
        self.failed_dir = self.work / "failed"
        self.deadline = time.monotonic() + self.rc.max_runtime
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="upload")
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._proc: subprocess.Popen[bytes] | None = None
        self._processed: set[Path] = set()
        self._next_index = 0
        self._submitted = 0
        self._notified_error = False
        self.state: dict[str, Any] = {}
        self.outcome = RecordOutcome(self.username)

    # ---- public ---------------------------------------------------------------------------------------------
    def request_stop(self) -> None:
        log.warning("Stop requested (runner is shutting down); finalizing current segment")
        self._stop.set()

    def run(self) -> RecordOutcome:
        self.work.mkdir(parents=True, exist_ok=True)
        self.failed_dir.mkdir(parents=True, exist_ok=True)
        try:
            info = get_live_info(self.username, self.secrets)
        except LiveCheckError as exc:
            self.outcome.error = str(exc)
            log.error("Cannot determine LIVE status: %s", exc)
            return self.outcome
        if not info.is_live:
            log.info("@%s is not live; nothing to record", self.username)
            self.outcome.stream_ended = True
            return self.outcome

        self.outcome.was_live, self.outcome.room_id = True, info.room_id
        self._begin_or_resume(info.room_id or "unknown", info.title)

        offline = check_errors = restarts_without_output = 0
        try:
            while not self._stop.is_set() and time.monotonic() < self.deadline:
                try:
                    info = get_live_info(self.username, self.secrets)
                except LiveCheckError as exc:
                    check_errors += 1
                    log.warning("LIVE check failed (%d/10): %s", check_errors, exc)
                    if check_errors >= 10:
                        self.outcome.error = f"LIVE check kept failing: {exc}"
                        break
                    self._stop.wait(self.rc.poll_interval)
                    continue
                check_errors = 0
                if not info.is_live:
                    offline += 1
                    log.info("@%s offline (%d/%d)", self.username, offline, self.rc.offline_grace_checks)
                    if offline >= self.rc.offline_grace_checks:
                        self.outcome.stream_ended = True
                        break
                    self._stop.wait(self.rc.poll_interval)
                    continue
                offline = 0

                stream = pick_stream(info.streams, self.rc.quality)
                if stream is None:
                    restarts_without_output += 1
                else:
                    log.info("Recording @%s (room %s) quality=%s", self.username, info.room_id, stream.name)
                    produced = self._run_ffmpeg(stream.url)
                    restarts_without_output = 0 if produced else restarts_without_output + 1
                if restarts_without_output >= self.rc.max_restarts:
                    self.outcome.error = f"ffmpeg produced no data {restarts_without_output} times in a row"
                    break
                self._stop.wait(3)
        finally:
            self._shutdown_ffmpeg()
            self._collect_segments(final=True)
            self._executor.shutdown(wait=True)

        if not self.outcome.stream_ended and self.outcome.error is None and not self._stop.is_set():
            # Time budget used up: if the stream is still live, ask the workflow to continue on a fresh runner.
            try:
                self.outcome.continue_needed = get_live_info(self.username, self.secrets).is_live
                self.outcome.stream_ended = not self.outcome.continue_needed
            except LiveCheckError:
                self.outcome.continue_needed = True
        elif self._stop.is_set() and not self.outcome.stream_ended:
            self.outcome.continue_needed = True  # cancelled mid-stream; the next monitor tick/chain resumes

        with self._lock:
            self.state["finished"] = self.outcome.stream_ended
            self.state["updated_at"] = datetime.now(timezone.utc).isoformat()
            self.state_store.save(self.username, self.state)
        if self.outcome.error:
            self._notify_error(f"@{self.username}: {self.outcome.error}")
        return self.outcome

    # ---- state / notifications ------------------------------------------------------------------------------
    def _begin_or_resume(self, room_id: str, title: str | None) -> None:
        saved = self.state_store.load(self.username)
        if saved.get("room_id") == room_id:
            log.info("Resuming known stream %s at part %s", room_id, saved.get("next_part", 1))
            saved["finished"] = False
            self.state = saved
            return
        self.state = {
            "room_id": room_id,
            "started_at": datetime.now(timezone.utc).isoformat(),
            "next_part": 1,
            "uploaded": [],
            "finished": False,
        }
        self.state_store.save(self.username, self.state)
        if self.cfg.telegram.notify_start:
            self._safe_message(f"🔴 @{self.username} is LIVE — recording started" + (f"\n{title}" if title else ""))

    def _safe_message(self, text: str) -> None:
        try:
            self.uploader.send_message(text)
        except Exception as exc:
            log.error("Could not send Telegram message: %s", exc)

    def _notify_error(self, text: str) -> None:
        if not self.cfg.telegram.notify_errors:
            return
        url = run_url()
        self._safe_message(f"⚠️ {text}" + (f"\nRun: {url}" if url else ""))

    # ---- ffmpeg ---------------------------------------------------------------------------------------------
    def _run_ffmpeg(self, url: str) -> bool:
        remaining = max(10, int(self.deadline - time.monotonic()))
        cmd = [
            "ffmpeg", "-hide_banner", "-loglevel", "warning", "-y",
            "-user_agent", UA, "-rw_timeout", "20000000",
            "-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5",
        ]
        if self.secrets.proxy.startswith("http"):
            cmd += ["-http_proxy", self.secrets.proxy]
        cmd += [
            "-i", url,
            "-map", "0:v:0?", "-map", "0:a:0?", "-c", "copy",
            "-t", str(remaining),
            "-f", "segment", "-segment_time", str(self.rc.segment_duration),
            "-segment_format", "mpegts", "-reset_timestamps", "1",
            "-segment_start_number", str(self._next_index),
            str(self.work / "seg_%05d.ts"),
        ]
        before = self._submitted
        with open(self.work / "ffmpeg.log", "ab") as logfh:
            self._proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=logfh)
            quit_sent = False
            while True:
                try:
                    self._proc.wait(timeout=3)
                    break
                except subprocess.TimeoutExpired:
                    pass
                self._collect_segments(final=False)
                if self._stop.is_set() and not quit_sent:
                    quit_sent = True
                    self._shutdown_ffmpeg(wait_only=False)
        rc = self._proc.returncode if self._proc else None
        self._proc = None
        log.info("ffmpeg exited with code %s", rc)
        self._collect_segments(final=True)
        return self._submitted > before

    def _shutdown_ffmpeg(self, wait_only: bool = False) -> None:
        proc = self._proc
        if proc is None or proc.poll() is not None:
            return
        try:
            if proc.stdin:
                proc.stdin.write(b"q")
                proc.stdin.flush()
            proc.wait(timeout=20)
        except Exception:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()

    # ---- segments -------------------------------------------------------------------------------------------
    def _collect_segments(self, final: bool) -> None:
        files = sorted(self.work.glob("seg_*.ts"))
        for f in files:
            m = SEG_RE.search(f.name)
            if m:
                self._next_index = max(self._next_index, int(m.group(1)) + 1)
        closed = files if final else files[:-1]  # the highest index is still being written
        for f in closed:
            if f in self._processed:
                continue
            self._processed.add(f)
            if f.stat().st_size < MIN_SEGMENT_BYTES:
                f.unlink(missing_ok=True)
                continue
            with self._lock:
                part = int(self.state.get("next_part", 1))
                self.state["next_part"] = part + 1
                self.state_store.save(self.username, self.state)
            self._submitted += 1
            self._executor.submit(self._process, f, part)

    def _process(self, src: Path, part: int) -> None:
        keep: list[Path] = [src]
        try:
            media = probe(src)
            if media.duration < 2:
                log.info("Discarding %s (%.1fs)", src.name, media.duration)
                src.unlink(missing_ok=True)
                return
            end = datetime.fromtimestamp(src.stat().st_mtime, tz=self.tz)
            cursor = end - timedelta(seconds=media.duration)
            try:
                out = remux(src, self.rc.format)
                if out != src:
                    src.unlink(missing_ok=True)
            except MediaError as exc:
                log.warning("Remux failed for %s (%s); sending raw .ts", src.name, exc)
                out = src
            keep = [out]
            pieces = split_by_size(out, self.uploader.max_bytes)
            keep = list(pieces) + ([out] if out not in pieces else [])
            for i, piece in enumerate(pieces, 1):
                pm: MediaInfo = probe(piece)
                caption = build_caption(self.username, cursor, pm.duration, part, (i, len(pieces)) if len(pieces) > 1 else None)
                log.info("Uploading %s (%.1f MB) via %s", piece.name, pm.size / 1e6, self.uploader.name)
                self.uploader.send_video(piece, caption, pm)
                piece.unlink(missing_ok=True)
                cursor += timedelta(seconds=pm.duration)
            if out.exists():
                out.unlink()
            with self._lock:
                self.state.setdefault("uploaded", []).append(f"part{part}")
                self.state_store.save(self.username, self.state)
                self.outcome.uploaded += 1
        except Exception as exc:
            log.exception("Part %d failed: %s", part, exc)
            self._stash(keep)
            with self._lock:
                self.outcome.failed += 1
            if not self._notified_error:
                self._notified_error = True
                self._notify_error(f"@{self.username}: part {part} could not be delivered ({exc}). Files kept as a workflow artifact.")

    def _stash(self, files: list[Path]) -> None:
        for f in files:
            if f.exists():
                try:
                    shutil.move(str(f), str(self.failed_dir / f.name))
                except OSError as exc:
                    log.error("Could not move %s: %s", f, exc)
