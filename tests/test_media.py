import shutil
import subprocess

import pytest

from tiktok_recorder.media import probe, remux, split_by_size

pytestmark = pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="ffmpeg not installed")


@pytest.fixture
def ts_file(tmp_path):
    out = tmp_path / "seg_00000.ts"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=size=320x240:rate=25",
                    "-f", "lavfi", "-i", "sine=frequency=440", "-t", "20", "-c:v", "libx264", "-g", "25",
                    "-b:v", "400k", "-c:a", "aac", str(out)], check=True)
    return out


def test_remux_probe_and_split(ts_file):
    mp4 = remux(ts_file, "mp4")
    info = probe(mp4)
    assert 19 < info.duration < 21 and info.width == 320
    limit = info.size // 3
    pieces = split_by_size(mp4, limit)
    assert len(pieces) >= 3 and all(p.stat().st_size <= limit for p in pieces)
    assert abs(sum(probe(p).duration for p in pieces) - info.duration) < 3
