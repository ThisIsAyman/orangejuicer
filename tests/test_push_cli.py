"""Tests for the Strava CLI integration."""

from datetime import date
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import main


def test_push_parser_supports_limit_before_or_after_command():
    parser = main.build_parser()
    assert parser.parse_args(["--limit", "3", "push"]).limit == 3
    args = parser.parse_args(["push", "--limit", "7", "--since", "2024-01-02"])
    assert args.limit == 7
    assert args.since == date(2024, 1, 2)
    with pytest.raises(SystemExit):
        parser.parse_args(["push", "--since", "not-a-date"])


def test_push_skips_ledger_and_records_uploaded(monkeypatch, tmp_path, capsys):
    from orangejuicer import client, storage, strava

    workouts = [SimpleNamespace(workout_id="old"), SimpleNamespace(workout_id="new")]
    otf = MagicMock()
    otf.get_workouts.return_value = workouts
    ledger = MagicMock()
    ledger.is_pushed.side_effect = lambda workout_id: workout_id == "old"
    uploader = MagicMock()
    uploader.upload_workout.return_value = SimpleNamespace(activity_id=123, duplicate=False)
    monkeypatch.setattr(client, "OTFClient", lambda **_: otf)
    monkeypatch.setattr(storage, "Storage", lambda _: ledger)
    monkeypatch.setattr(strava, "StravaClient", lambda **_: uploader)

    args = main.build_parser().parse_args(["--output-dir", str(tmp_path), "push"])
    main.cmd_push(args)

    otf.get_telemetry.assert_called_once_with("new")
    ledger.mark_pushed.assert_called_once_with("new", 123)
    assert "old: skipped-duplicate" in capsys.readouterr().out


def test_push_dry_run_never_uploads_or_writes_ledger(monkeypatch, tmp_path):
    from orangejuicer import client, storage, strava

    otf = MagicMock()
    otf.get_workouts.return_value = [SimpleNamespace(workout_id="../unsafe")]
    ledger = MagicMock()
    uploader = MagicMock()
    monkeypatch.setattr(client, "OTFClient", lambda **_: otf)
    monkeypatch.setattr(storage, "Storage", lambda _: ledger)
    monkeypatch.setattr(strava, "StravaClient", uploader)
    monkeypatch.setattr(strava, "build_tcx", lambda *_, **__: b"<tcx/>")
    args = main.build_parser().parse_args(["--output-dir", str(tmp_path), "push", "--dry-run"])

    main.cmd_push(args)

    uploader.assert_not_called()
    ledger.mark_pushed.assert_not_called()
    assert [path.read_bytes() for path in tmp_path.glob("*.tcx")] == [b"<tcx/>"]


def test_push_stops_at_rate_limit(monkeypatch, tmp_path):
    from orangejuicer import client, storage, strava

    otf = MagicMock()
    otf.get_workouts.return_value = [
        SimpleNamespace(workout_id="first"), SimpleNamespace(workout_id="second")
    ]
    ledger = MagicMock()
    ledger.is_pushed.return_value = False
    uploader = MagicMock()
    uploader.upload_workout.side_effect = strava.RateLimitError()
    monkeypatch.setattr(client, "OTFClient", lambda **_: otf)
    monkeypatch.setattr(storage, "Storage", lambda _: ledger)
    monkeypatch.setattr(strava, "StravaClient", lambda **_: uploader)
    args = main.build_parser().parse_args(["--output-dir", str(tmp_path), "push"])

    with pytest.raises(strava.RateLimitError):
        main.cmd_push(args)

    assert uploader.upload_workout.call_count == 1
    ledger.mark_pushed.assert_not_called()


def test_push_displays_rotated_refresh_token(monkeypatch, tmp_path, capsys):
    from orangejuicer import client, storage, strava

    otf = MagicMock()
    otf.get_workouts.return_value = [SimpleNamespace(workout_id="new")]
    ledger = MagicMock()
    ledger.is_pushed.return_value = False

    def make_uploader(auth, **kwargs):
        auth._on_token_update(SimpleNamespace(refresh_token="replacement"))
        uploader = MagicMock()
        uploader.upload_workout.return_value = SimpleNamespace(activity_id=1, duplicate=False)
        return uploader

    monkeypatch.setattr(client, "OTFClient", lambda **_: otf)
    monkeypatch.setattr(storage, "Storage", lambda _: ledger)
    monkeypatch.setattr(strava, "StravaClient", make_uploader)
    args = main.build_parser().parse_args(["--output-dir", str(tmp_path), "push"])
    main.cmd_push(args)
    assert "STRAVA_REFRESH_TOKEN=replacement" in capsys.readouterr().out


def test_push_force_uploads_despite_ledger(monkeypatch, tmp_path):
    from orangejuicer import client, storage, strava

    otf = MagicMock()
    otf.get_workouts.return_value = [SimpleNamespace(workout_id="old")]
    ledger = MagicMock()
    ledger.is_pushed.return_value = True
    uploader = MagicMock()
    uploader.upload_workout.return_value = SimpleNamespace(activity_id=2, duplicate=False)
    monkeypatch.setattr(client, "OTFClient", lambda **_: otf)
    monkeypatch.setattr(storage, "Storage", lambda _: ledger)
    monkeypatch.setattr(strava, "StravaClient", lambda **_: uploader)
    args = main.build_parser().parse_args(["--output-dir", str(tmp_path), "push", "--force"])

    main.cmd_push(args)

    uploader.upload_workout.assert_called_once()
    ledger.mark_pushed.assert_called_once_with("old", 2)
