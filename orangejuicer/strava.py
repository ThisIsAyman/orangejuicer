"""Read-only, approximate Strava activity checks for TCX exports."""

from __future__ import annotations

import http.client
import json
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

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
