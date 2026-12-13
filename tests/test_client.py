"""Tests for orangejuicer.client"""

from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

from otf_api.models.workouts import Telemetry

from orangejuicer.client import OTFClient, WorkoutRecord


def _make_workout_mock(**kwargs):
    """Return a mock that mimics an otf-api workout object."""
    defaults = {
        "workout_id": "abc-123",
        "class_date": date(2024, 3, 15),
        "coach": "Coach Mike",
        "calories_burned": 500,
        "splat_points": 18,
        "step_count": 8000,
        "active_time": 3600,
        "avg_heart_rate": 142,
        "max_heart_rate": 170,
        "heart_rate_zones": {"gray": 5, "blue": 10, "green": 15, "orange": 20, "red": 5},
        "studio": SimpleNamespace(name="Test Studio"),
    }
    defaults.update(kwargs)
    return SimpleNamespace(**defaults)


class TestWorkoutRecord:
    def test_from_api_basic(self):
        mock = _make_workout_mock()
        record = WorkoutRecord.from_api(mock)
        assert record.workout_id == "abc-123"
        assert record.workout_date == date(2024, 3, 15)
        assert record.calories_burned == 500
        assert record.splat_points == 18
        assert record.avg_heart_rate == 142

    def test_from_api_zone_time(self):
        mock = _make_workout_mock()
        record = WorkoutRecord.from_api(mock)
        assert record.zone_time_minutes == {
            "gray": 5.0,
            "blue": 10.0,
            "green": 15.0,
            "orange": 20.0,
            "red": 5.0,
        }

    def test_from_api_missing_fields_use_defaults(self):
        record = WorkoutRecord.from_api(SimpleNamespace())
        assert record.calories_burned == 0
        assert record.splat_points == 0
        assert record.zone_time_minutes == {}

    def test_real_model_fields_and_no_guessed_end_time(self):
        local = datetime(2024, 3, 15, 8, 30)
        start = datetime(2024, 3, 15, 12, 30, tzinfo=timezone.utc)
        workout = SimpleNamespace(
            performance_summary_id="summary-id",
            otf_class=SimpleNamespace(starts_at=local, starts_at_utc=start, ends_at=local),
            heart_rate=SimpleNamespace(avg_hr=142, peak_hr=170),
            active_time_seconds=1234,
            zone_time_minutes=SimpleNamespace(model_dump=lambda: {"green": 10}),
        )
        record = WorkoutRecord.from_api(workout)
        assert (record.workout_id, record.workout_date) == ("summary-id", local.date())
        assert record.start_time == start
        assert record.end_time is None
        assert (record.avg_heart_rate, record.max_heart_rate) == (142, 170)
        assert record.active_time_seconds == 1234
        assert record.zone_time_minutes == {"green": 10.0}

    def test_class_coach_and_max_hr_are_normalized(self):
        record = WorkoutRecord.from_api(SimpleNamespace(
            otf_class=SimpleNamespace(starts_at=datetime(2024, 3, 15, 9), coach="Coach Mike"),
            studio=SimpleNamespace(name="Test Studio"),
            heart_rate=SimpleNamespace(avg_hr=142, max_hr=170),
        ))
        assert (record.workout_date, record.coach, record.studio_name) == (
            date(2024, 3, 15), "Coach Mike", "Test Studio",
        )
        assert (record.avg_heart_rate, record.max_heart_rate) == (142, 170)

    def test_naive_and_invalid_timestamps_are_not_assumed(self):
        record = WorkoutRecord.from_api(SimpleNamespace(
            start_time="2024-03-15T08:30:00", end_time="not a date"
        ))
        assert record.start_time is None
        assert record.end_time is None

    def test_explicit_aware_timestamps_are_preserved(self):
        record = WorkoutRecord.from_api(SimpleNamespace(
            start_time="2024-03-15T08:30:00-04:00", end_time="2024-03-15T13:30:00Z"
        ))
        assert record.start_time.isoformat() == "2024-03-15T08:30:00-04:00"
        assert record.end_time.isoformat() == "2024-03-15T13:30:00+00:00"


class TestOTFClient:
    def _make_client_with_mock_otf(self, workouts):
        mock_otf = MagicMock()
        mock_otf.workouts.get_workouts.return_value = workouts
        mock_otf.workouts.get_lifetime_workouts.return_value = workouts

        auth = MagicMock()
        auth.get_client.return_value = mock_otf

        client = OTFClient(auth=auth)
        return client

    def test_get_workouts_returns_records(self):
        mock_workout = _make_workout_mock()
        client = self._make_client_with_mock_otf([mock_workout])
        records = client.get_workouts(limit=10)
        assert len(records) == 1
        assert isinstance(records[0], WorkoutRecord)

    def test_get_workouts_date_filter(self):
        early = _make_workout_mock(class_date=date(2024, 1, 1))
        late = _make_workout_mock(class_date=date(2024, 6, 1))
        client = self._make_client_with_mock_otf([early, late])

        records = client.get_workouts(start_date=date(2024, 3, 1))
        assert len(records) == 1
        assert records[0].workout_date == date(2024, 6, 1)
        client._otf.workouts.get_workouts.assert_called_once_with(
            start_date=date(2024, 3, 1), end_date=None
        )

    def test_get_workouts_end_date_filter(self):
        early = _make_workout_mock(class_date=date(2024, 1, 1))
        late = _make_workout_mock(class_date=date(2024, 6, 1))
        client = self._make_client_with_mock_otf([early, late])

        records = client.get_workouts(end_date=date(2024, 2, 28))
        assert len(records) == 1
        assert records[0].workout_date == date(2024, 1, 1)
        client._otf.workouts.get_lifetime_workouts.assert_called_once_with()

    def test_get_member_stats_handles_error(self):
        mock_otf = MagicMock()
        mock_otf.workouts.get_member_lifetime_stats_in_studio.side_effect = Exception("API error")

        auth = MagicMock()
        auth.get_client.return_value = mock_otf

        client = OTFClient(auth=auth)
        result = client.get_member_stats()
        assert result == {}

    def test_telemetry_real_model_and_cache(self, tmp_path):
        from orangejuicer.storage import Storage

        model = Telemetry(
            memberUuid="member",
            classHistoryUuid="summary",
            classStartTime="2024-03-15T12:30:00Z",
            telemetry=[
                {"relativeTimestamp": 5, "hr": 130, "aggSplats": 0, "aggCalories": 1},
                {"relativeTimestamp": 10, "hr": None, "aggSplats": 0, "aggCalories": 2},
            ],
        )
        otf = MagicMock()
        otf.workouts.get_telemetry.return_value = model
        auth = MagicMock()
        auth.get_client.return_value = otf
        storage = Storage(tmp_path)
        client = OTFClient(auth, storage)
        expected = [{"time": "2024-03-15T12:30:05+00:00", "heart_rate": 130}]
        assert client.get_telemetry("summary") == expected
        assert OTFClient(auth, Storage(tmp_path)).get_telemetry("summary") == expected
        otf.workouts.get_telemetry.assert_called_once_with("summary")
        assert "member" not in next(tmp_path.glob("telemetry-*.json")).read_text()

    def test_telemetry_missing_or_naive_time_not_fabricated_or_cached(self, tmp_path):
        from orangejuicer.storage import Storage

        otf = MagicMock()
        otf.workouts.get_telemetry.return_value = Telemetry(
            memberUuid="member", classHistoryUuid="id",
            telemetry=[{"relativeTimestamp": 5, "hr": 130, "aggSplats": 0, "aggCalories": 1}],
        )
        auth = MagicMock()
        auth.get_client.return_value = otf
        client = OTFClient(auth, Storage(tmp_path))
        assert client.get_telemetry("id") == []
        otf.workouts.get_telemetry.return_value = Telemetry(
            memberUuid="member", classHistoryUuid="id", classStartTime="2024-03-15T12:30:00",
            telemetry=[{"relativeTimestamp": 5, "hr": 130, "aggSplats": 0, "aggCalories": 1}],
        )
        assert client.get_telemetry("id") == []
        assert otf.workouts.get_telemetry.call_count == 2
        assert not list(tmp_path.glob("telemetry-*.json"))
