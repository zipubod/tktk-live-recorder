from __future__ import annotations

import json
import logging
import math
import subprocess
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)


class MediaError(RuntimeError):
    pass


@dataclass(frozen=True)
class MediaInfo:
    duration: float
    width: int
    height: int
    size: int


def _run(cmd: list[str], timeout: int = 900) -> subprocess.CompletedProcess[str]:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise MediaError(f"{cmd[0]} failed to run: {exc}") from exc
    if proc.returncode != 0:
        raise MediaError(f"{cmd[0]} exited {proc.returncode}: {proc.stderr.strip()[-400:]}")
    return proc


def probe(path: Path) -> MediaInfo:
    proc = _run(["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)], 120)
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise MediaError(f"ffprobe returned invalid JSON for {path.name}") from exc
    video = next((s for s in data.get("streams", []) if s.get("codec_type") == "video"), {})
    duration = float((data.get("format") or {}).get("duration") or video.get("duration") or 0)
    return MediaInfo(duration, int(video.get("width") or 0), int(video.get("height") or 0), path.stat().st_size)


def remux(src: Path, fmt: str) -> Path:
    """Lossless container change (.ts -> .mp4/.mkv). Returns src for fmt == 'ts'."""
    if fmt == "ts":
        return src
    dst = src.with_suffix(f".{fmt}")
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(src), "-map", "0:v:0?", "-map", "0:a:0?", "-c", "copy"]
    if fmt == "mp4":
        cmd += ["-bsf:a", "aac_adtstoasc", "-movflags", "+faststart"]
    cmd.append(str(dst))
    try:
        _run(cmd)
    except MediaError:
        dst.unlink(missing_ok=True)
        raise
    return dst


def split_by_size(path: Path, max_bytes: int, _depth: int = 0) -> list[Path]:
    """Lossless split (keyframe-aligned) so every piece is <= max_bytes."""
    if path.stat().st_size <= max_bytes:
        return [path]
    if _depth >= 3:
        raise MediaError(f"Could not split {path.name} below {max_bytes} bytes")
    info = probe(path)
    if info.duration <= 0:
        raise MediaError(f"Cannot split {path.name}: unknown duration")
    parts = math.ceil(path.stat().st_size / (max_bytes * 0.85))
    seg_time = max(info.duration / parts, 2.0)
    pattern = f"{path.stem}_s{_depth}_%03d{path.suffix}"
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(path),
        "-map", "0:v:0?", "-map", "0:a:0?", "-c", "copy",
        "-f", "segment", "-segment_time", f"{seg_time:.2f}", "-reset_timestamps", "1",
    ]
    if path.suffix == ".mp4":
        cmd += ["-segment_format_options", "movflags=+faststart"]
    cmd.append(str(path.with_name(pattern)))
    _run(cmd)
    pieces = sorted(path.parent.glob(f"{path.stem}_s{_depth}_*{path.suffix}"))  # evaluated once, before recursion
    result: list[Path] = []
    for piece in pieces:
        if piece.stat().st_size > max_bytes:
            result.extend(split_by_size(piece, max_bytes, _depth + 1))
            piece.unlink(missing_ok=True)
        else:
            result.append(piece)
    log.info("Split %s into %d pieces", path.name, len(result))
    return result
