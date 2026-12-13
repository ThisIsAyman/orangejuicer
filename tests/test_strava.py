import io
import json
from datetime import datetime, timezone
from unittest import TestCase
from unittest.mock import MagicMock, Mock, patch
from urllib.error import HTTPError
from xml.etree import ElementTree as ET

import pytest

from orangejuicer import strava
from orangejuicer.strava import (
    RateLimitError,
    StravaAPIError,
    StravaClient,
    UploadResult,
    build_tcx,
)

TCX_NS = {"tcx": "http://www.garmin.com/xmlschemas/TrainingCenterDatabase/v2"}


def _response(payload):
    response = MagicMock()
    response.__enter__.return_value = response
    response.read.return_value = json.dumps(payload).encode()
    return response


class FakeAuth:
    access_token = "secret-access-token"

    def __init__(self):
        self.calls = []

    def get_access_token(self, force_refresh=False):
        self.calls.append(force_refresh)
        return self.access_token


class StravaClientTests(TestCase):
    def test_build_tcx_uses_aware_telemetry_timestamps_and_heart_rate(self):
        xml = build_tcx(
            {"calories_burned": 300},
            [
                {"time": "2025-01-02T03:04:05+02:00", "heart_rate": 140},
                {
                    "time": datetime(2025, 1, 2, 1, 4, 10, tzinfo=timezone.utc),
                    "heart_rate": 150,
                },
            ],
        )
        root = ET.fromstring(xml)
        self.assertEqual(
            root.findtext(".//tcx:Activity/tcx:Id", namespaces=TCX_NS),
            "2025-01-02T01:04:05Z",
        )
        self.assertEqual(
            root.findtext(".//tcx:Trackpoint/tcx:HeartRateBpm/tcx:Value", namespaces=TCX_NS),
            "140",
        )
        self.assertEqual(root.findtext(".//tcx:Calories", namespaces=TCX_NS), "300")
        lap = root.find(".//tcx:Lap", namespaces=TCX_NS)
        children = [child.tag.rsplit("}", 1)[-1] for child in lap]
        self.assertEqual(children[-3:], ["Intensity", "TriggerMethod", "Track"])
        self.assertEqual(root.findtext(".//tcx:Intensity", namespaces=TCX_NS), "Active")
        self.assertEqual(root.findtext(".//tcx:TriggerMethod", namespaces=TCX_NS), "Manual")

    def test_build_tcx_rejects_missing_or_naive_timestamps_without_inventing_them(self):
        with self.assertRaisesRegex(ValueError, "aware start timestamp"):
            build_tcx({"workout_date": "2025-01-02"}, [])
        with self.assertRaisesRegex(ValueError, "include a timezone"):
            build_tcx({}, [{"time": datetime(2025, 1, 2, 3, 4, 5)}])

    def test_upload_workout_polls_and_returns_activity_id(self):
        auth = FakeAuth()
        client = StravaClient(auth=auth)
        responses = [_response({"id": 789}), _response({"activity_id": 456})]
        with patch("orangejuicer.strava.urlopen", side_effect=responses) as urlopen_mock:
            with patch("orangejuicer.strava.time.sleep") as sleep_mock:
                result = client.upload_workout(
                    {
                        "workout_id": "123",
                        "start_time": datetime(2025, 1, 2, tzinfo=timezone.utc),
                    },
                    [{"time": "2025-01-02T00:00:00Z", "heart_rate": 130}],
                )

        self.assertEqual(result, UploadResult(activity_id=456, duplicate=False))
        self.assertEqual(auth.calls, [False, False])
        sleep_mock.assert_not_called()
        upload_request = urlopen_mock.call_args_list[0].args[0]
        authorization = upload_request.get_header("Authorization")
        self.assertTrue(authorization.startswith("Bearer "))
        self.assertIn(auth.access_token, authorization)
        self.assertIn(b"data_type", upload_request.data)
        self.assertIn(b"TrainingCenterDatabase", upload_request.data)
        self.assertIn(b'name="external_id"\r\n\r\notf-123', upload_request.data)
        self.assertIn(b"OrangeTheory Fitness (OTF) workout", upload_request.data)
        self.assertIn(b'name="activity_type"\r\n\r\nWorkout', upload_request.data)

    def test_duplicate_upload_with_activity_id_is_explicit_success(self):
        client = StravaClient(auth=FakeAuth())
        with patch(
            "orangejuicer.strava.urlopen",
            return_value=_response(
                {"id": 789, "activity_id": 456, "error": "duplicate activity"}
            ),
        ):
            result = client.upload_workout(
                {
                    "workout_id": "123",
                    "start_time": datetime(2025, 1, 2, tzinfo=timezone.utc),
                },
                [],
            )
        self.assertEqual(result, UploadResult(activity_id=456, duplicate=True))

    def test_duplicate_upload_error_text_is_parsed_for_activity_id(self):
        client = StravaClient(auth=FakeAuth())
        duplicate_error = HTTPError(
            "https://www.strava.com/api/v3/uploads",
            409,
            "duplicate",
            None,
            io.BytesIO(b'{"message":"Duplicate of activity 456"}'),
        )
        with patch("orangejuicer.strava.urlopen", side_effect=duplicate_error):
            result = client.upload_workout(
                {
                    "workout_id": "123",
                    "start_time": datetime(2025, 1, 2, tzinfo=timezone.utc),
                },
                [],
            )
        self.assertEqual(result, UploadResult(activity_id="456", duplicate=True))

    def test_upload_polling_timeout_is_bounded_and_includes_upload_id(self):
        client = StravaClient(auth=FakeAuth())
        responses = [_response({"id": 789})] + [
            _response({"status": "processing"}) for _ in range(10)
        ]
        with patch("orangejuicer.strava.urlopen", side_effect=responses) as urlopen_mock:
            with patch("orangejuicer.strava.time.sleep"):
                with self.assertRaisesRegex(StravaAPIError, "789.*timed out"):
                    client.upload_workout(
                        {
                            "workout_id": "123",
                            "start_time": datetime(2025, 1, 2, tzinfo=timezone.utc),
                        },
                        [],
                    )
        self.assertEqual(urlopen_mock.call_count, 11)

    def test_empty_telemetry_uses_record_start_without_fabricating_time(self):
        xml = build_tcx(
            {
                "start_time": datetime(2025, 1, 2, 3, 0, tzinfo=timezone.utc),
                "activity_type": "running",
                "active_time_seconds": 1800,
                "avg_heart_rate": 130,
                "max_heart_rate": 160,
            },
            [],
        )
        root = ET.fromstring(xml)
        activity = root.find(".//tcx:Activity", namespaces=TCX_NS)
        self.assertEqual(activity.attrib["Sport"], "Running")
        self.assertEqual(root.findtext(".//tcx:TotalTimeSeconds", namespaces=TCX_NS), "1800")
        self.assertEqual(
            root.findtext(".//tcx:AverageHeartRateBpm/tcx:Value", namespaces=TCX_NS), "130"
        )
        self.assertEqual(
            root.findtext(".//tcx:MaximumHeartRateBpm/tcx:Value", namespaces=TCX_NS), "160"
        )
        self.assertEqual(
            root.findtext(".//tcx:Trackpoint/tcx:Time", namespaces=TCX_NS),
            "2025-01-02T03:00:00Z",
        )

    def test_selected_activity_type_maps_to_tcx_sport_and_zero_duration_uses_telemetry(self):
        xml = build_tcx(
            {
                "start_time": datetime(2025, 1, 2, 3, 0, tzinfo=timezone.utc),
                "active_time_seconds": 0,
            },
            [
                {"time": "2025-01-02T03:00:00Z"},
                {"time": "2025-01-02T03:30:00Z"},
            ],
            activity_type="Run",
        )
        root = ET.fromstring(xml)
        self.assertEqual(
            root.find(".//tcx:Activity", namespaces=TCX_NS).attrib["Sport"], "Running"
        )
        self.assertEqual(root.findtext(".//tcx:TotalTimeSeconds", namespaces=TCX_NS), "1800")

    def test_api_retries_unauthorized_once_and_does_not_expose_token(self):
        auth = FakeAuth()
        client = StravaClient(auth=auth)
        unauthorized = HTTPError(
            "https://www.strava.com/api/v3/athlete/activities",
            401,
            "unauthorized",
            None,
            io.BytesIO(b'{"message":"invalid"}'),
        )
        with patch(
            "orangejuicer.strava.urlopen",
            side_effect=[unauthorized, _response([])],
        ):
            self.assertEqual(client.list_recent_activities(), [])
        self.assertEqual(auth.calls, [False, True])

    def test_api_timeout_is_bounded_and_does_not_expose_token(self):
        client = StravaClient(auth=FakeAuth())
        with patch(
            "orangejuicer.strava.urlopen",
            side_effect=TimeoutError("secret-access-token"),
        ) as urlopen_mock:
            with self.assertRaisesRegex(StravaAPIError, "network error") as error:
                client.list_recent_activities()
        self.assertEqual(urlopen_mock.call_args.kwargs["timeout"], 30)
        self.assertNotIn("secret-access-token", str(error.exception))

    def test_rate_limit_has_special_exception_and_retry_delay(self):
        client = StravaClient(auth=FakeAuth())
        rate_limited = HTTPError(
            "https://www.strava.com/api/v3/athlete/activities",
            429,
            "rate limited",
            {"Retry-After": "17"},
            io.BytesIO(b"{}"),
        )
        with patch("orangejuicer.strava.urlopen", side_effect=rate_limited):
            with self.assertRaises(RateLimitError) as error:
                client.list_recent_activities()
        self.assertEqual(error.exception.retry_after, 17)
        self.assertNotIn("secret-access-token", str(error.exception))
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
