from pathlib import Path

import pytest

from tiktok_recorder import telegram as tg
from tiktok_recorder.logging_setup import redact
from tiktok_recorder.media import MediaInfo
from tiktok_recorder.recorder import build_caption


class Resp:
    def __init__(self, status, body):
        self.status_code, self._body, self.text = status, body, str(body)
        self.ok = status < 400

    def json(self):
        return self._body


class FakeSession:
    def __init__(self, responses):
        self.responses, self.calls = list(responses), 0

    def post(self, url, **kw):
        self.calls += 1
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(tg.time, "sleep", lambda s: None)


def make(responses, retries=4):
    s = FakeSession(responses)
    return tg.BotApiUploader("123456:SECRET", "-100", retries, s), s


def test_retries_on_429_and_5xx_then_succeeds(tmp_path):
    up, s = make([Resp(429, {"ok": False, "parameters": {"retry_after": 1}}), Resp(502, {}), Resp(200, {"ok": True, "result": {}})])
    f = tmp_path / "a.mp4"
    f.write_bytes(b"x" * 10)
    up.send_video(f, "cap", MediaInfo(5, 10, 10, 10))
    assert s.calls == 3


def test_permanent_error_is_not_retried():
    up, s = make([Resp(400, {"ok": False, "description": "chat not found"})])
    with pytest.raises(tg.TelegramError) as e:
        up.send_message("hi")
    assert e.value.permanent and s.calls == 1


def test_exhausted_retries_raise_and_token_is_redacted():
    import requests
    up, _ = make([requests.ConnectionError("https://api.telegram.org/bot123456:SECRET/sendMessage")] * 2, retries=2)
    with pytest.raises(tg.TelegramError) as e:
        up.send_message("hi")
    assert "SECRET" not in str(e.value)


def test_redact_and_caption():
    assert redact("token 123456:SECRET end", ["123456:SECRET"]) == "token *** end"
    from datetime import datetime, timezone
    cap = build_caption("alice", datetime(2026, 12, 4, 10, 0, tzinfo=timezone.utc), 3599.6, 2, (1, 3))
    assert "@alice" in cap and "2026-12-04 10:00:00 UTC" in cap and "1:00:00" in cap and "Part 2 (1/3)" in cap
