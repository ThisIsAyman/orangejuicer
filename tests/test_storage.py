"""Tests for the persistent push ledger and telemetry cache."""

import json
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from orangejuicer.storage import Storage


def test_ledger_persists_and_force_replaces_activity(tmp_path):
    storage = Storage(tmp_path)
    assert not storage.is_pushed("workout")
    storage.mark_pushed("workout", 123)
    storage.mark_pushed("other", "abc")
    storage.mark_pushed("workout", 456)
    assert Storage(tmp_path).is_pushed("workout")
    assert json.loads((tmp_path / "pushed.json").read_text()) == {
        "workout": "456", "other": "abc"
    }


@pytest.mark.parametrize("contents", [
    "not-json", "null", "[]", '{"id": null}', '{"id": 123}', '{"id": ""}',
    '{"id": "a", "id": "b"}',
])
def test_corrupt_ledger_fails_closed(tmp_path, contents):
    path = tmp_path / "pushed.json"
    path.write_text(contents)
    storage = Storage(tmp_path)
    with pytest.raises(ValueError):
        storage.is_pushed("id")
    with pytest.raises(ValueError):
        storage.mark_pushed("id", "new")
    assert path.read_text() == contents


def test_ledger_concurrent_writers_preserve_entries(tmp_path):
    def write(i):
        Storage(tmp_path).mark_pushed(str(i), i)

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(write, range(30)))
    assert len(json.loads((tmp_path / "pushed.json").read_text())) == 30


def test_cache_hashed_path_expiry_and_corruption(tmp_path):
    storage = Storage(tmp_path)
    workout_id = "../../unsafe"
    points = [{"time": "2024-01-01T10:00:00+00:00", "heart_rate": 140}]
    assert storage.get_cached_telemetry(workout_id) is None
    storage.cache_telemetry(workout_id, points)
    paths = list(tmp_path.glob("telemetry-*.json"))
    assert len(paths) == 1
    assert storage.get_cached_telemetry(workout_id) == points
    paths[0].write_text(json.dumps({"created": time.time() - 86401, "points": points}))
    assert storage.get_cached_telemetry(workout_id) is None
    paths[0].write_text("{")
    assert storage.get_cached_telemetry(workout_id) is None
    paths[0].write_text(json.dumps({"created": time.time(), "points": [
        {"time": "2024-01-01T10:00:00", "heart_rate": 140}
    ]}))
    assert storage.get_cached_telemetry(workout_id) is None


def test_cache_rejects_unexpected_or_sensitive_fields(tmp_path):
    storage = Storage(tmp_path)
    with pytest.raises(ValueError):
        storage.cache_telemetry("id", [
            {"time": "2024-01-01T10:00:00Z", "heart_rate": 140, "token": "secret"}
        ])
    assert not list(tmp_path.glob("telemetry-*.json"))
