"""Create and upload TCX workouts to Strava using its v3 API."""

from __future__ import annotations

import http.client
import json
import re
import time
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from xml.etree import ElementTree as ET

from orangejuicer.strava_auth import (
    RateLimitError,
    StravaAPIError,
    StravaAuth,
    retry_after_seconds,
)

_API_ROOT = "https://www.strava.com/api/v3"
_TCX_NS = "http://www.garmin.com/xmlschemas/TrainingCenterDatabase/v2"
_XSI_NS = "http://www.w3.org/2001/XMLSchema-instance"
ET.register_namespace("", _TCX_NS)
ET.register_namespace("xsi", _XSI_NS)


# Backwards-compatible, descriptive alias.
StravaRateLimitError = RateLimitError

@dataclass(frozen=True)
class UploadResult:
    """Outcome of an upload; duplicate is true only when Strava identifies it."""

    activity_id: int | str
    duplicate: bool = False


def _field(record: Any, *names: str) -> Any:
    for name in names:
        if isinstance(record, dict):
            value = record.get(name)
        else:
            value = getattr(record, name, None)
        if value is not None:
            return value
    return None


def _parse_aware_time(value: Any) -> datetime:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            raise ValueError("Telemetry timestamps must be valid ISO-8601 values.") from None
    if not isinstance(value, datetime):
        raise ValueError("Telemetry timestamps must be aware datetimes or ISO-8601 strings.")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Telemetry timestamps must include a timezone.")
    return value.astimezone(timezone.utc)


def build_tcx(
    record: Any,
    telemetry: list[dict[str, Any]],
    activity_type: str | None = None,
) -> bytes:
    """Serialize a record and HR telemetry to TCX.

    Every trackpoint timestamp must be supplied by telemetry. The activity
    start uses an aware start value on the record when available, otherwise
    the first telemetry timestamp. A date-only or naive value is never turned
    into a made-up time.
    """
    parsed_points: list[tuple[datetime, Any]] = []
    for point in telemetry:
        if not isinstance(point, dict) or "time" not in point:
            raise ValueError("Each telemetry point must contain a time.")
        parsed_points.append((_parse_aware_time(point["time"]), point.get("heart_rate")))

    start_value = _field(record, "start_time", "started_at", "start_date", "datetime")
    start_time: datetime | None = None
    if start_value is not None:
        try:
            start_time = _parse_aware_time(start_value)
        except ValueError:
            # A date-only workout_date is not a timestamp and cannot establish
            # the TCX start; use actual timestamped telemetry if present.
            if not isinstance(start_value, date) or isinstance(start_value, datetime):
                raise
    if start_time is None and parsed_points:
        start_time = parsed_points[0][0]
    if start_time is None:
        raise ValueError(
            "TCX requires an aware start timestamp from the record or telemetry."
        )
    if not parsed_points:
        # A supplied workout start is real source data, so it can also serve as
        # the sole timestamp when the optional telemetry series is empty.
        parsed_points.append((start_time, None))

    root = ET.Element(f"{{{_TCX_NS}}}TrainingCenterDatabase", {
        f"{{{_XSI_NS}}}schemaLocation":
            f"{_TCX_NS} http://www.garmin.com/xmlschemas/TrainingCenterDatabasev2.xsd"
    })
    activities = ET.SubElement(root, f"{{{_TCX_NS}}}Activities")
    sport = str(activity_type or _field(record, "activity_type") or "Other").strip().casefold()
    sport = {
        "running": "Running",
        "run": "Running",
        "biking": "Biking",
        "bike": "Biking",
        "cycling": "Biking",
        "ride": "Biking",
        "other": "Other",
    }.get(sport, "Other")
    activity = ET.SubElement(
        activities, f"{{{_TCX_NS}}}Activity", {"Sport": sport}
    )
    ET.SubElement(activity, f"{{{_TCX_NS}}}Id").text = _format_time(start_time)
    lap = ET.SubElement(
        activity,
        f"{{{_TCX_NS}}}Lap",
        {"StartTime": _format_time(start_time)},
    )
    elapsed_seconds = (
        max(0, int((parsed_points[-1][0] - parsed_points[0][0]).total_seconds()))
        if len(parsed_points) > 1
        else 0
    )
    duration = _field(record, "active_time_seconds", "active_time")
    if duration is not None:
        try:
            record_duration = int(duration)
        except (TypeError, ValueError):
            raise ValueError("Workout duration must be numeric.") from None
        if record_duration > 0:
            elapsed_seconds = record_duration
    ET.SubElement(lap, f"{{{_TCX_NS}}}TotalTimeSeconds").text = str(elapsed_seconds)
    ET.SubElement(lap, f"{{{_TCX_NS}}}DistanceMeters").text = "0"
    ET.SubElement(lap, f"{{{_TCX_NS}}}Calories").text = str(
        max(0, int(_field(record, "calories_burned", "calories") or 0))
    )
    heart_rates = [int(value) for _, value in parsed_points if value is not None]
    avg_hr = _field(record, "avg_heart_rate")
    max_hr = _field(record, "max_heart_rate")
    if heart_rates:
        avg_hr = round(sum(heart_rates) / len(heart_rates))
        max_hr = max(heart_rates)
    if avg_hr is not None:
        value = _validated_heart_rate(avg_hr)
        node = ET.SubElement(lap, f"{{{_TCX_NS}}}AverageHeartRateBpm")
        ET.SubElement(node, f"{{{_TCX_NS}}}Value").text = str(value)
    if max_hr is not None:
        value = _validated_heart_rate(max_hr)
        node = ET.SubElement(lap, f"{{{_TCX_NS}}}MaximumHeartRateBpm")
        ET.SubElement(node, f"{{{_TCX_NS}}}Value").text = str(value)
    ET.SubElement(lap, f"{{{_TCX_NS}}}Intensity").text = "Active"
    ET.SubElement(lap, f"{{{_TCX_NS}}}TriggerMethod").text = "Manual"
    track = ET.SubElement(lap, f"{{{_TCX_NS}}}Track")
    for timestamp, heart_rate in parsed_points:
        trackpoint = ET.SubElement(track, f"{{{_TCX_NS}}}Trackpoint")
        ET.SubElement(trackpoint, f"{{{_TCX_NS}}}Time").text = _format_time(timestamp)
        if heart_rate is not None:
            bpm = _validated_heart_rate(heart_rate)
            hr = ET.SubElement(trackpoint, f"{{{_TCX_NS}}}HeartRateBpm")
            ET.SubElement(hr, f"{{{_TCX_NS}}}Value").text = str(bpm)
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def _format_time(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _validated_heart_rate(value: Any) -> int:
    try:
        bpm = int(value)
    except (TypeError, ValueError):
        raise ValueError("Heart-rate values must be numeric.") from None
    if bpm < 1 or bpm > 255:
        raise ValueError("Heart-rate values must be between 1 and 255 bpm.")
    return bpm


class StravaClient:
    """Access Strava activities and upload workouts.

    ``upload_workout`` returns :class:`UploadResult` with ``activity_id`` and
    ``duplicate`` fields. Uploads are polled for a bounded number of attempts;
    a 401 is refreshed and retried once. The caller should persist rotated
    credentials from ``auth.token_update.as_env()`` after the call.
    """

    def __init__(self, auth: StravaAuth | None = None, activity_type: str = "Workout") -> None:
        self._auth = auth or StravaAuth()
        self.activity_type = activity_type

    def list_recent_activities(self, limit: int = 30) -> list[dict[str, Any]]:
        """Return up to *limit* recent athlete activities."""
        if not 1 <= limit <= 200:
            raise ValueError("Activity limit must be between 1 and 200.")
        result = self._request("GET", f"/athlete/activities?{urlencode({'per_page': limit})}")
        if not isinstance(result, list):
            raise StravaAPIError("Strava returned an invalid activity list.")
        return result

    def upload_workout(
        self, record: Any, telemetry: list[dict[str, Any]]
    ) -> UploadResult:
        """Upload a TCX workout and return its Strava activity ID.

        Duplicate errors count as success only when Strava supplies the
        existing ``activity_id``. The returned result then has
        ``duplicate=True``. Errors without an activity ID are raised.
        """
        tcx = build_tcx(record, telemetry, activity_type=self.activity_type)
        name = str(
            _field(record, "name", "workout_name")
            or f"{self.activity_type} {_record_label(record, telemetry)}"
        )[:250]
        boundary = f"----orangejuicer-{uuid.uuid4().hex}"
        fields = {
            "data_type": "tcx",
            "name": name,
            "activity_type": self.activity_type,
            "description": _upload_description(record),
            "external_id": f"otf-{_record_id(record)}",
        }
        body = _multipart(
            fields,
            "file",
            "workout.tcx",
            "application/vnd.garmin.tcx+xml",
            tcx,
            boundary,
        )
        try:
            upload = self._request(
                "POST",
                "/uploads",
                body=body,
                headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
            )
        except StravaAPIError as exc:
            duplicate = _duplicate_result(exc.response_data)
            if duplicate is not None:
                return duplicate
            raise

        if not isinstance(upload, dict):
            raise StravaAPIError("Strava returned an invalid upload response.")
        duplicate = _duplicate_result(upload)
        if duplicate is not None:
            return duplicate
        activity_id = upload.get("activity_id")
        if activity_id:
            return UploadResult(activity_id=activity_id)
        upload_id = upload.get("id")
        if not upload_id:
            raise StravaAPIError("Strava upload response did not include an upload ID.")

        for attempt in range(10):
            status = self._request("GET", f"/uploads/{upload_id}")
            if not isinstance(status, dict):
                raise StravaAPIError("Strava returned an invalid upload status.")
            duplicate = _duplicate_result(status)
            if duplicate is not None:
                return duplicate
            activity_id = status.get("activity_id")
            if activity_id:
                return UploadResult(activity_id=activity_id)
            if status.get("error"):
                raise StravaAPIError("Strava could not process the uploaded workout.")
            if attempt < 9:
                time.sleep(1)
        raise StravaAPIError(f"Strava upload {upload_id} processing timed out.")

    def _request(
        self,
        method: str,
        path: str,
        *,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> Any:
        for attempt in range(2):
            token = self._auth.get_access_token(force_refresh=attempt == 1)
            request_headers = dict(headers or {})
            request_headers["Authorization"] = "Bearer " + token
            request = Request(
                f"{_API_ROOT}{path}",
                data=body,
                headers=request_headers,
                method=method,
            )
            try:
                with urlopen(request, timeout=30) as response:
                    raw = response.read()
            except HTTPError as exc:
                response_data = _safe_json(exc.read())
                if exc.code == 429:
                    raise RateLimitError(
                        retry_after_seconds(
                            exc.headers.get("Retry-After") if exc.headers else None
                        )
                    ) from None
                error = StravaAPIError(
                    f"Strava API request failed (HTTP {exc.code}).",
                    status=exc.code,
                    response_data=response_data,
                )
                if exc.code == 401 and attempt == 0:
                    continue
                raise error from None
            except (URLError, TimeoutError, OSError):
                raise StravaAPIError(
                    "Strava API request failed due to a network error."
                ) from None
            if not raw:
                return {}
            try:
                return json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                raise StravaAPIError("Strava returned an invalid API response.") from None
        raise StravaAPIError("Strava authentication failed after one refresh attempt.", status=401)


def _record_label(record: Any, telemetry: list[dict[str, Any]]) -> str:
    start = _field(record, "start_time", "started_at", "start_date", "datetime")
    if isinstance(start, datetime):
        try:
            return _format_time(_parse_aware_time(start))[:10]
        except ValueError:
            pass
    if telemetry:
        try:
            return _format_time(_parse_aware_time(telemetry[0]["time"]))[:10]
        except (ValueError, KeyError, TypeError):
            pass
    return "Workout"


def _record_id(record: Any) -> str:
    value = _field(record, "workout_id", "id")
    if value is None or not str(value).strip():
        raise ValueError("A workout_id is required to create a stable Strava external_id.")
    return str(value).strip()


def _upload_description(record: Any) -> str:
    details = ["OrangeTheory Fitness (OTF) workout"]
    coach = _field(record, "coach")
    studio = _field(record, "studio_name")
    if coach:
        details.append(f"Coach: {coach}")
    if studio:
        details.append(f"Studio: {studio}")
    return " | ".join(details)[:1000]


def _multipart(
    fields: dict[str, str],
    file_field: str,
    filename: str,
    content_type: str,
    content: bytes,
    boundary: str,
) -> bytes:
    chunks: list[bytes] = []
    for name, value in fields.items():
        chunks.extend(
            [
                f"--{boundary}\r\n".encode(),
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode(),
                value.encode("utf-8"),
                b"\r\n",
            ]
        )
    chunks.extend(
        [
            f"--{boundary}\r\n".encode(),
            (
                f'Content-Disposition: form-data; name="{file_field}"; '
                f'filename="{filename}"\r\n'
            ).encode(),
            f"Content-Type: {content_type}\r\n\r\n".encode(),
            content,
            b"\r\n",
            f"--{boundary}--\r\n".encode(),
        ]
    )
    return b"".join(chunks)


def _safe_json(raw: bytes) -> dict[str, Any]:
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {}
    if not isinstance(value, dict):
        return {}
    return {
        key: value[key]
        for key in ("activity_id", "error", "status", "message")
        if key in value
    }


def _duplicate_result(payload: dict[str, Any]) -> UploadResult | None:
    duplicate_text = " ".join(
        str(payload.get(key, "")) for key in ("error", "status", "message")
    ).casefold()
    activity_id = payload.get("activity_id")
    if activity_id is None and "duplicate" in duplicate_text:
        match = re.search(
            r"duplicate(?:d)?(?:\s+upload)?\s+(?:of\s+)?activity\s+#?(\d+)",
            duplicate_text,
        )
        if match:
            activity_id = match.group(1)
    if activity_id and "duplicate" in duplicate_text:
        return UploadResult(activity_id=activity_id, duplicate=True)
    return None


START_TOLERANCE = 15 * 60
DURATION_TOLERANCE = 10 * 60
PAGE_SIZE = 200


class StravaCheckError(Exception):
    """The Strava activity list could not be checked completely."""


def workout_details(workout):
    """Return a reliable UTC start and positive duration, or None."""
    try:
        start = datetime.fromisoformat(str(workout["starts_at"]).replace("Z", "+00:00"))
        duration = int(workout["active_time_seconds"])
        if start.tzinfo is None or start.utcoffset() is None or duration <= 0:
            return None
        return start.astimezone(timezone.utc), duration
    except (KeyError, TypeError, ValueError, OverflowError):
        return None


def fetch_activities(token, starts):
    """Read all pages of activities covering the supplied UTC start times."""
    if not token:
        raise StravaCheckError("STRAVA_ACCESS_TOKEN is not set")
    if not starts:
        return []
    after = int((min(starts) - timedelta(seconds=START_TOLERANCE + 1)).timestamp())
    before = int((max(starts) + timedelta(seconds=START_TOLERANCE + 1)).timestamp())
    activities = []
    page = 1
    while True:
        params = urlencode({"after": after, "before": before, "per_page": PAGE_SIZE, "page": page})
        conn = http.client.HTTPSConnection("www.strava.com", timeout=30)
        try:
            conn.request(
                "GET",
                f"/api/v3/athlete/activities?{params}",
                headers={"Authorization": "Bearer " + token, "Accept": "application/json"},
            )
            response = conn.getresponse()
            if response.status != 200:
                raise StravaCheckError(f"Strava returned HTTP {response.status}")
            data = json.loads(response.read())
        except (OSError, http.client.HTTPException, ValueError) as exc:
            raise StravaCheckError("could not retrieve Strava activities") from exc
        finally:
            conn.close()
        if not isinstance(data, list) or not all(isinstance(item, dict) for item in data):
            raise StravaCheckError("Strava returned an unexpected activity list")
        activities.extend(data)
        if len(data) < PAGE_SIZE:
            return activities
        page += 1


def find_matches(details, activities):
    """Return candidates within both start and elapsed-duration tolerances."""
    start, duration = details
    matches = []
    for activity in activities:
        try:
            activity_start = datetime.fromisoformat(
                str(activity["start_date"]).replace("Z", "+00:00")
            )
            elapsed = int(activity["elapsed_time"])
            activity_id = int(activity["id"])
            if activity_start.tzinfo is None or elapsed <= 0 or activity_id <= 0:
                continue
            start_diff = abs((activity_start - start).total_seconds())
            duration_diff = abs(elapsed - duration)
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        if start_diff <= START_TOLERANCE and duration_diff <= DURATION_TOLERANCE:
            matches.append((activity, start_diff, duration_diff))
    return matches
