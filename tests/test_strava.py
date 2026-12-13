import io
import json
from datetime import datetime, timezone
from unittest import TestCase
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError
from xml.etree import ElementTree as ET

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
