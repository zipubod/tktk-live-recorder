from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from .config import USERNAME_RE, Config, ConfigError, Secrets, load_config
from .logging_setup import setup_logging
from .media import probe
from .recorder import Recorder, build_caption
from .state import StateStore
from .telegram import build_uploader
from .tiktok import LiveCheckError, get_live_info, make_session

log = logging.getLogger("tiktok_recorder")


def _gh_output(**values: object) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            for key, value in values.items():
                fh.write(f"{key}={value}\n")


def cmd_check(cfg: Config, secrets: Secrets, _args: argparse.Namespace) -> int:
    session = make_session(secrets)
    live: list[str] = []
    errors = 0
    for username in cfg.accounts:
        try:
            info = get_live_info(username, secrets, session)
        except LiveCheckError as exc:
            errors += 1
            log.error("%s", exc)
            continue
        log.info("@%s: %s", username, "LIVE" if info.is_live else "offline")
        if info.is_live:
            live.append(username)
    print(json.dumps(live))
    _gh_output(live=json.dumps(live))
    if errors == len(cfg.accounts):
        log.error("Every account check failed (TikTok blocking this IP? set TIKTOK_PROXY).")
        return 1
    return 0


def cmd_record(cfg: Config, secrets: Secrets, args: argparse.Namespace) -> int:
    username = args.username.strip().lstrip("@").lower()
    if not USERNAME_RE.match(username):
        raise ConfigError(f"Invalid username: {username!r}")
    if username not in cfg.accounts:
        raise ConfigError(f"@{username} is not in config.yaml; refusing to record (authorization guard)")
    uploader = build_uploader(cfg, secrets)
    recorder = Recorder(cfg, secrets, username, uploader, StateStore(cfg.state_dir))
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: recorder.request_stop())
    outcome = None
    try:
        outcome = recorder.run()
    finally:
        o = recorder.outcome
        _gh_output(**{"continue": str(o.continue_needed).lower(), "uploaded": o.uploaded, "failed": o.failed})
    log.info("Outcome: %s", outcome)
    return 0 if (outcome.error is None and outcome.failed == 0) else 1


def cmd_send(cfg: Config, secrets: Secrets, args: argparse.Namespace) -> int:
    """Manually (re)deliver a file, e.g. one downloaded from a 'leftovers' artifact."""
    uploader = build_uploader(cfg, secrets)
    path = Path(args.file)
    media = probe(path)
    tz = ZoneInfo(cfg.recording.timezone)
    start = datetime.fromtimestamp(path.stat().st_mtime, tz) - timedelta(seconds=media.duration)
    caption = args.caption or build_caption(args.username, start, media.duration, args.part)
    uploader.send_video(path, caption, media)
    log.info("Sent %s", path)
    return 0


def cmd_test_telegram(cfg: Config, secrets: Secrets, _args: argparse.Namespace) -> int:
    build_uploader(cfg, secrets).send_message("✅ TikTok LIVE recorder: Telegram connection works.")
    log.info("Test message sent")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tiktok_recorder")
    parser.add_argument("--config", default=os.environ.get("CONFIG_FILE", "config.yaml"))
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check", help="print the JSON list of accounts that are LIVE right now")
    rec = sub.add_parser("record", help="record one account until it ends or the time budget is used")
    rec.add_argument("--username", required=True)
    send = sub.add_parser("send", help="upload a local file to Telegram")
    send.add_argument("--file", required=True)
    send.add_argument("--username", required=True)
    send.add_argument("--part", type=int, default=1)
    send.add_argument("--caption")
    sub.add_parser("test-telegram", help="send a test message")
    args = parser.parse_args(argv)

    try:
        secrets = Secrets.from_env()
        setup_logging(secrets.sensitive_values(), args.verbose)
        cfg = load_config(args.config)
        handler = {"check": cmd_check, "record": cmd_record, "send": cmd_send, "test-telegram": cmd_test_telegram}[args.command]
        return handler(cfg, secrets, args)
    except ConfigError as exc:
        logging.getLogger("tiktok_recorder").error("Configuration error: %s", exc)
        return 2
    except Exception:
        logging.getLogger("tiktok_recorder").exception("Fatal error")
        return 1


if __name__ == "__main__":
    sys.exit(main())
