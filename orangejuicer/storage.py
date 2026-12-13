"""Persistent push ledger and per-member telemetry cache.

Use a separate output directory for each OTF account. Ledger corruption is an
error, never an indication that a workout has not been pushed.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import time
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

if os.name == "nt":
    import msvcrt
else:
    import fcntl


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate key in JSON storage")
        result[key] = value
    return result


def _id(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{name} must be a non-empty string")
    return value


def _valid_points(points: Any) -> bool:
    if not isinstance(points, list):
        return False
    for point in points:
        if not isinstance(point, dict) or set(point) != {"time", "heart_rate"}:
            return False
        timestamp, hr = point["time"], point["heart_rate"]
        if not isinstance(timestamp, str) or isinstance(hr, bool) or not isinstance(hr, (int, float)):
            return False
        if not math.isfinite(hr):
            return False
        try:
            parsed = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
            if parsed.tzinfo is None or parsed.utcoffset() is None:
                return False
        except ValueError:
            return False
    return True


class Storage:
    """Atomic ledger and 24-hour cache, with no credentials or raw API responses."""

    def __init__(self, output_dir: str | os.PathLike[str]) -> None:
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._ledger = self.output_dir / "pushed.json"
        self._lock = self.output_dir / ".pushed.lock"

    @contextmanager
    def _ledger_lock(self) -> Iterator[None]:
        fd = os.open(self._lock, os.O_CREAT | os.O_RDWR, 0o600)
        with os.fdopen(fd, "r+b") as lock:
            if os.name == "nt":
                if os.fstat(lock.fileno()).st_size == 0:
                    lock.write(b"\0")
                    lock.flush()
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
            else:
                fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                yield
            finally:
                if os.name == "nt":
                    lock.seek(0)
                    msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(lock, fcntl.LOCK_UN)

    def _read_ledger(self) -> dict[str, str]:
        try:
            with self._ledger.open(encoding="utf-8") as file:
                data = json.load(file, object_pairs_hook=_unique_object)
        except FileNotFoundError:
            return {}
        except (ValueError, UnicodeError) as exc:
            raise ValueError("Invalid push ledger") from exc
        if not isinstance(data, dict) or any(
            not isinstance(key, str) or not key or not isinstance(value, str) or not value
            for key, value in data.items()
        ):
            raise ValueError("Invalid push ledger")
        return data

    def _write_json(self, path: Path, data: Any) -> None:
        temp = self.output_dir / f".orangejuicer-{uuid.uuid4().hex}.tmp"
        try:
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                json.dump(data, file, allow_nan=False)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)

    def is_pushed(self, workout_id: str) -> bool:
        """Check the durable ledger; malformed or unreadable ledgers raise."""
        _id(workout_id, "workout_id")
        with self._ledger_lock():
            return workout_id in self._read_ledger()

    def mark_pushed(self, workout_id: str, activity_id: str | int) -> None:
        """Record a successful push, preserving all other ledger entries."""
        _id(workout_id, "workout_id")
        if isinstance(activity_id, bool) or not isinstance(activity_id, (str, int)):
            raise ValueError("activity_id must be a non-empty string or integer")
        activity_id = _id(str(activity_id), "activity_id")
        with self._ledger_lock():
            ledger = self._read_ledger()
            ledger[workout_id] = activity_id
            self._write_json(self._ledger, ledger)

    def _cache_path(self, workout_id: str) -> Path:
        digest = hashlib.sha256(_id(workout_id, "workout_id").encode("utf-8")).hexdigest()
        return self.output_dir / f"telemetry-{digest}.json"

    def get_cached_telemetry(self, workout_id: str) -> list[dict[str, Any]] | None:
        """Return cached normalized points, or None for a miss, expiry or corruption."""
        path = self._cache_path(workout_id)
        try:
            with path.open(encoding="utf-8") as file:
                data = json.load(file, object_pairs_hook=_unique_object)
            created = data["created"]
            points = data["points"]
            if (isinstance(created, bool) or not isinstance(created, (int, float))
                    or not 0 <= time.time() - created < 86400 or not _valid_points(points)):
                return None
            return points
        except (OSError, ValueError, UnicodeError, KeyError, TypeError):
            return None

    def cache_telemetry(self, workout_id: str, points: list[dict[str, Any]]) -> None:
        """Cache only normalized, timestamped heart-rate points."""
        path = self._cache_path(workout_id)
        if not _valid_points(points):
            raise ValueError("Invalid telemetry points")
        self._write_json(path, {"created": time.time(), "points": points})
