"""Fetch workout and performance data from the OrangeTheory Fitness API.

All network calls are delegated to the ``otf-api`` library.  The methods in
this class normalise the raw API responses into plain Python
:class:`dict` / :class:`list` structures so the rest of the codebase does not
depend on ``otf-api`` internals.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, datetime
from math import isfinite
from typing import Any

from orangejuicer.auth import OTFAuth
from orangejuicer.storage import Storage

logger = logging.getLogger(__name__)


def _get(obj: Any, *attrs: str, default: Any = None) -> Any:
    for attr in attrs:
        val = obj.get(attr) if isinstance(obj, dict) else getattr(obj, attr, None)
        if val is not None:
            return val
    return default


def _aware_datetime(value: Any) -> datetime | None:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if isinstance(value, datetime) and value.tzinfo is not None and value.utcoffset() is not None:
        return value
    return None


@dataclass
class WorkoutRecord:
    """A single OTF workout, normalised from the API response."""

    workout_id: str
    workout_date: date
    coach: str
    studio_name: str
    calories_burned: int
    splat_points: int
    step_count: int
    active_time_seconds: int
    avg_heart_rate: int | None
    max_heart_rate: int | None
    zone_time_minutes: dict[str, float] = field(default_factory=dict)
    raw: dict[str, Any] = field(default_factory=dict, repr=False)
    start_time: datetime | None = None
    end_time: datetime | None = None

    @classmethod
    def from_api(cls, data: Any) -> "WorkoutRecord":
        """Build a :class:`WorkoutRecord` from an ``otf-api`` workout object."""
        raw_dict: dict[str, Any] = {}
        try:
            raw_dict = data.model_dump() if hasattr(data, "model_dump") else {}
        except Exception:
            pass

        otf_class = _get(data, "otf_class")
        start_time = (
            _aware_datetime(_get(data, "start_time", "starts_at"))
            or _aware_datetime(_get(otf_class, "starts_at_utc"))
            or _aware_datetime(_get(otf_class, "starts_at"))
            or _aware_datetime(_get(_get(data, "telemetry"), "class_start_time"))
        )
        # BookingV2Class.ends_at is an estimated duration, not an API timestamp.
        end_time = (
            _aware_datetime(_get(data, "end_time", "ends_at"))
            or _aware_datetime(_get(otf_class, "ends_at_utc"))
        )
        workout_date = _get(data, "class_date") or _get(otf_class, "starts_at")
        if isinstance(workout_date, datetime):
            workout_date = workout_date.date()
        elif not isinstance(workout_date, date):
            workout_date = start_time.date() if start_time else date.today()

        # Heart-rate zone breakdown (keys: gray, blue, green, orange, red)
        zone_time: dict[str, float] = {}
        hr_zones = _get(data, "zone_time_minutes", "heart_rate_zones", "hr_zones")
        if hr_zones and hasattr(hr_zones, "model_dump"):
            hr_zones = hr_zones.model_dump()
        if hr_zones and isinstance(hr_zones, dict):
            zone_time = {k: float(v or 0) for k, v in hr_zones.items()}

        heart_rate = _get(data, "heart_rate")
        return cls(
            workout_id=str(_get(data, "performance_summary_id", "workout_id", "id", default="")),
            workout_date=workout_date,
            coach=str(_get(data, "coach", default="")),
            studio_name=str(getattr(getattr(data, "studio", None), "name", None) or ""),
            calories_burned=int(_get(data, "calories_burned", default=0) or 0),
            splat_points=int(_get(data, "splat_points", default=0) or 0),
            step_count=int(_get(data, "step_count", default=0) or 0),
            active_time_seconds=int(_get(data, "active_time_seconds", "active_time", default=0) or 0),
            avg_heart_rate=_get(data, "avg_heart_rate", default=_get(heart_rate, "avg_hr")),
            max_heart_rate=_get(data, "max_heart_rate", default=_get(heart_rate, "peak_hr")),
            zone_time_minutes=zone_time,
            raw=raw_dict,
            start_time=start_time,
            end_time=end_time,
        )


class OTFClient:
    """High-level client for fetching OTF data.

    Parameters
    ----------
    auth:
        An :class:`~orangejuicer.auth.OTFAuth` instance.  When *None* a new
        instance is created using environment variables.
    storage:
        Optional per-member storage for caching normalized telemetry.
    """

    def __init__(self, auth: OTFAuth | None = None, storage: Storage | None = None) -> None:
        self._auth = auth or OTFAuth()
        self._storage = storage
        self._otf = None  # lazy initialisation

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _ensure_connected(self) -> None:
        if self._otf is None:
            logger.info("Authenticating with OrangeTheory Fitness API …")
            self._otf = self._auth.get_client()
            logger.info("Authentication successful.")

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def get_workouts(
        self,
        limit: int = 100,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> list[WorkoutRecord]:
        """Return a list of :class:`WorkoutRecord` for the authenticated member.

        Parameters
        ----------
        limit:
            Maximum number of workouts to retrieve (most recent first).
        start_date / end_date:
            Optional date range filter.
        """
        self._ensure_connected()
        logger.info("Fetching up to %d workouts …", limit)

        raw_workouts: list[Any] = []
        try:
            if start_date:
                raw_workouts = self._otf.workouts.get_workouts(  # type: ignore[union-attr]
                    start_date=start_date, end_date=end_date
                )
            else:
                raw_workouts = self._otf.workouts.get_lifetime_workouts()  # type: ignore[union-attr]
        except Exception:
            logger.error("Failed to fetch workouts.")
            raise

        records = [WorkoutRecord.from_api(w) for w in raw_workouts]

        if start_date:
            records = [r for r in records if r.workout_date >= start_date]
        if end_date:
            records = [r for r in records if r.workout_date <= end_date]

        records.sort(key=lambda r: r.workout_date, reverse=True)
        records = records[:max(0, limit)]
        logger.info("Retrieved %d workout records.", len(records))
        return records

    def get_telemetry(self, workout_id: str) -> list[dict[str, Any]]:
        """Return timestamped heart-rate points for a performance summary ID.

        Points without an aware timestamp or numeric heart rate are omitted. An
        empty result is not cached, so a later fetch can discover available data.
        """
        if not isinstance(workout_id, str) or not workout_id:
            raise ValueError("workout_id must be a non-empty string")
        if self._storage is not None:
            cached = self._storage.get_cached_telemetry(workout_id)
            if cached is not None:
                return cached
        self._ensure_connected()
        response = self._otf.workouts.get_telemetry(workout_id)  # type: ignore[union-attr]
        points = []
        skipped = 0
        for item in _get(response, "telemetry", default=[]):
            timestamp = _aware_datetime(_get(item, "timestamp", "time"))
            hr = _get(item, "hr", "heart_rate")
            if timestamp is None or isinstance(hr, bool) or not isinstance(hr, (int, float)):
                skipped += 1
                continue
            if not isfinite(hr):
                skipped += 1
                continue
            points.append({"time": timestamp.isoformat(), "heart_rate": hr})
        if skipped:
            logger.warning("Skipped %d telemetry points missing valid timestamps or heart rates.", skipped)
        if points and self._storage is not None:
            self._storage.cache_telemetry(workout_id, points)
        return points

    def get_member_stats(self) -> dict[str, Any]:
        """Return a summary dict with aggregate member statistics."""
        self._ensure_connected()
        try:
            stats = self._otf.get_member_stats()  # type: ignore[union-attr]
            if hasattr(stats, "model_dump"):
                return stats.model_dump()
            return dict(stats) if stats else {}
        except Exception as exc:
            logger.warning("Could not fetch member stats: %s", exc)
            return {}

    def get_performance_summary(self) -> dict[str, Any]:
        """Return lifetime / recent performance summary."""
        self._ensure_connected()
        try:
            summary = self._otf.get_performance_summary()  # type: ignore[union-attr]
            if hasattr(summary, "model_dump"):
                return summary.model_dump()
            return dict(summary) if summary else {}
        except Exception as exc:
            logger.warning("Could not fetch performance summary: %s", exc)
            return {}
