"""
Activity feed service — thread-safe in-memory store of current and recent backend activities.
Used by AutomationManager (and optionally RSS/LLM) to expose "what the system is doing"
for the enhanced monitoring UI. Call add_current when starting work, complete when done.
"""

import logging
import threading
from collections import deque
from datetime import datetime, timezone
from typing import Any

logger = logging.getLogger(__name__)

_MAX_RECENT = 100


class ActivityFeedService:
    """Thread-safe store of current and recent activities for monitoring UI."""

    def __init__(self, max_recent: int = _MAX_RECENT):
        self._current: dict[str, dict[str, Any]] = {}
        self._recent: deque = deque(maxlen=max_recent)
        self._lock = threading.Lock()

    def add_current(self, activity_id: str, message: str, **meta: Any) -> None:
        """Record that an activity has started. Replaces any existing with same id."""
        now = datetime.now(timezone.utc).isoformat()
        with self._lock:
            self._current[activity_id] = {
                "id": activity_id,
                "message": message,
                "started_at": now,
                "last_progress_at": now,
                **{k: v for k, v in meta.items() if v is not None},
            }

    def touch_current(
        self,
        activity_id: str,
        *,
        message: str | None = None,
        **meta: Any,
    ) -> None:
        """Heartbeat for long phases — updates last_progress_at without resetting started_at."""
        now = datetime.now(timezone.utc).isoformat()
        with self._lock:
            entry = self._current.get(activity_id)
            if not entry:
                return
            entry["last_progress_at"] = now
            if message is not None:
                entry["message"] = message
            for k, v in meta.items():
                if v is not None:
                    entry[k] = v

    def complete(
        self, activity_id: str, success: bool = True, error_message: str | None = None
    ) -> None:
        """Mark activity as done; move from current to recent."""
        with self._lock:
            entry = self._current.pop(activity_id, None)
            if not entry:
                return
            entry["completed_at"] = datetime.now(timezone.utc).isoformat()
            entry["success"] = success
            if error_message:
                entry["error_message"] = error_message
            self._recent.appendleft(entry)

    def prune_stale_current(
        self,
        *,
        max_idle_seconds: float,
        activity_id_prefix: str | None = None,
    ) -> int:
        """
        Drop current rows with no progress heartbeat for too long (zombie UI rows).
        Returns count pruned.
        """
        if max_idle_seconds <= 0:
            return 0
        now = datetime.now(timezone.utc)
        pruned = 0
        with self._lock:
            for aid in list(self._current.keys()):
                if activity_id_prefix and not str(aid).startswith(activity_id_prefix):
                    continue
                entry = self._current.get(aid)
                if not entry:
                    continue
                raw = entry.get("last_progress_at") or entry.get("started_at")
                if not raw:
                    continue
                try:
                    ts = str(raw).strip()
                    if ts.endswith("Z"):
                        ts = ts[:-1] + "+00:00"
                    dt = datetime.fromisoformat(ts)
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    idle = (now - dt).total_seconds()
                except Exception:
                    continue
                if idle > max_idle_seconds:
                    self._current.pop(aid, None)
                    entry["completed_at"] = now.isoformat()
                    entry["success"] = False
                    entry["error_message"] = (
                        f"Stale activity cleared after {int(idle)}s without progress"
                    )
                    self._recent.appendleft(entry)
                    pruned += 1
        return pruned

    def get_snapshot(self, recent_limit: int = 50) -> dict[str, Any]:
        """Return current activities and recent completed (for API)."""
        with self._lock:
            current_list = list(self._current.values())
            recent_list = list(self._recent)[:recent_limit]
        return {
            "current": current_list,
            "recent": recent_list,
        }


# Singleton for use by AutomationManager and API
_feed: ActivityFeedService | None = None
_feed_lock = threading.Lock()


def get_activity_feed() -> ActivityFeedService:
    global _feed
    if _feed is None:
        with _feed_lock:
            if _feed is None:
                _feed = ActivityFeedService()
    return _feed
