"""Tests for optional, read-only Strava duplicate detection."""

import json
from datetime import datetime, timezone
from unittest.mock import Mock

import pytest

from orangejuicer import strava

WORKOUT = {
    "starts_at": "2026-04-18T09:15:00+00:00",
    "active_time_seconds": 3600,
}
ACTIVITY = {
    "id": 123,
    "name": "Workout",
    "start_date": "2026-04-18T09:20:00Z",
    "elapsed_time": 3900,
}


def test_matches_require_both_time_and_duration():
    details = strava.workout_details(WORKOUT)
    activities = [
        ACTIVITY,
        {**ACTIVITY, "id": 124, "start_date": "2026-04-18T09:30:01Z"},
        {**ACTIVITY, "id": 125, "elapsed_time": 4201},
        {**ACTIVITY, "id": 126, "start_date": "2026-04-18T09:30:00Z", "elapsed_time": 4200},
        {"id": 127},
    ]
    matches = strava.find_matches(details, activities)
    assert [(a["id"], start, duration) for a, start, duration in matches] == [
        (123, 300, 300),
        (126, 900, 600),
    ]


@pytest.mark.parametrize(
    "changes",
    [
        {"starts_at": "2026-04-18"},
        {"starts_at": "2026-04-18T09:15:00"},
        {"starts_at": None},
        {"active_time_seconds": 0},
        {"active_time_seconds": None},
    ],
)
def test_missing_or_unreliable_workout_details(changes):
    assert strava.workout_details({**WORKOUT, **changes}) is None


def test_timezone_offsets_are_compared_in_utc():
    workout = {**WORKOUT, "starts_at": "2026-04-18T05:15:00-04:00"}
    assert strava.find_matches(strava.workout_details(workout), [ACTIVITY])[0][1] == 300


def test_fetch_paginates_with_authorization(monkeypatch):
    responses = []
    requests = []

    def connection(*args, **kwargs):
        response = Mock(status=200)
        response.read.return_value = json.dumps(responses.pop(0)).encode()
        conn = Mock()
        conn.getresponse.return_value = response
        requests.append(conn)
        return conn

    monkeypatch.setattr(strava.http.client, "HTTPSConnection", connection)
    responses.extend([[ACTIVITY] * strava.PAGE_SIZE, [ACTIVITY]])
    result = strava.fetch_activities("test-token", [datetime(2026, 4, 18, tzinfo=timezone.utc)])
    assert len(result) == 201
    assert "page=1" in requests[0].request.call_args.args[1]
    assert "page=2" in requests[1].request.call_args.args[1]
    assert (
        requests[0].request.call_args.kwargs["headers"]["Authorization"] == "Bearer " + "test-token"
    )
    assert all(conn.request.call_args.args[0] == "GET" for conn in requests)
    assert all(conn.close.called for conn in requests)


@pytest.mark.parametrize("status,body", [(401, b"{}"), (200, b"not-json"), (200, b"{}")])
def test_fetch_failures_are_reported(monkeypatch, status, body):
    conn = Mock()
    conn.getresponse.return_value = Mock(status=status, read=Mock(return_value=body))
    monkeypatch.setattr(strava.http.client, "HTTPSConnection", lambda *a, **k: conn)
    with pytest.raises(strava.StravaCheckError):
        strava.fetch_activities("test-token", [datetime(2026, 4, 18, tzinfo=timezone.utc)])
    assert conn.close.called


def test_token_required():
    with pytest.raises(strava.StravaCheckError, match="STRAVA_ACCESS_TOKEN"):
        strava.fetch_activities(None, [])


@pytest.mark.parametrize("result", ["match", "none", "failure", "unchecked", "disabled"])
def test_export_never_skips_workouts(tmp_path, monkeypatch, capsys, result):
    import main
    from orangejuicer.db import get_connection

    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    start = WORKOUT["starts_at"] if result != "unchecked" else "2026-04-18T09:15:00"
    conn.execute(
        "INSERT INTO workouts "
        "(performance_summary_id, workout_date, starts_at, active_time_seconds) "
        "VALUES (?, ?, ?, ?)",
        ("abc", "2026-04-18", start, 3600),
    )
    conn.commit()
    conn.close()
    monkeypatch.setenv("OJ_DB_PATH", str(db_path))
    monkeypatch.setenv("STRAVA_ACCESS_TOKEN", "test-token")
    fetch = Mock(return_value=[ACTIVITY] if result == "match" else [])
    if result == "failure":
        fetch.side_effect = strava.StravaCheckError("test failure")
    monkeypatch.setattr(strava, "fetch_activities", fetch)
    args = main.build_parser().parse_args(
        ["export", "--format", "tcx", "--output", str(tmp_path / "out")]
        + ([] if result == "disabled" else ["--strava-check"])
    )
    main.cmd_export(args)
    output = capsys.readouterr().out
    assert (tmp_path / "out" / "2026-04-18_abc.tcx").exists()
    assert (tmp_path / "out" / "2026-04-18_abc.txt").exists()
    if result == "match":
        assert "https://www.strava.com/activities/123" in output
        assert "start difference 300s, duration difference 300s" in output
    elif result == "none":
        assert "no possible match found" in output
    elif result == "failure":
        assert "no workouts were checked" in output
    elif result == "unchecked":
        assert "not checked" in output
    else:
        fetch.assert_not_called()
