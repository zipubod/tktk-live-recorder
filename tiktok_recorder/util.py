from __future__ import annotations

import os


def format_duration(seconds: float) -> str:
    s = int(round(max(0, seconds)))
    return f"{s // 3600:d}:{(s % 3600) // 60:02d}:{s % 60:02d}"


def run_url() -> str | None:
    """URL of the current GitHub Actions run (None when running locally)."""
    server = os.environ.get("GITHUB_SERVER_URL")
    repo = os.environ.get("GITHUB_REPOSITORY")
    run_id = os.environ.get("GITHUB_RUN_ID")
    if server and repo and run_id:
        return f"{server}/{repo}/actions/runs/{run_id}"
    return None
