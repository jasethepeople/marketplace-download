"""Clock injection point. Tests monkeypatch `now` for deterministic time."""
from __future__ import annotations

from datetime import datetime, timezone


def _system_now() -> datetime:
    return datetime.now(timezone.utc)


now = _system_now