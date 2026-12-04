from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)


class StateStore:
    """One small JSON file per account. In CI the directory is a git branch ('state')."""

    def __init__(self, directory: str | Path):
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)

    def _path(self, username: str) -> Path:
        return self.dir / f"{username.lower()}.json"

    def load(self, username: str) -> dict[str, Any]:
        try:
            return json.loads(self._path(username).read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (json.JSONDecodeError, OSError) as exc:
            log.warning("Ignoring unreadable state for @%s: %s", username, exc)
            return {}

    def save(self, username: str, data: dict[str, Any]) -> None:
        path = self._path(username)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(tmp, path)
