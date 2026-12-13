"""Tests for the Antigravity (Google) provider."""

from __future__ import annotations

import json
import sqlite3
import subprocess
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

from ai_coding_usage_tracker import paths
from ai_coding_usage_tracker.providers import antigravity

SUCCESS_TEXT = json.dumps(
    {
        "status": "SUCCESS",
        "response": "Gemini Models\tWeekly Limit Remaining\t26%\t2026-12-19T04:37:06Z\n",
        "command": {
            "name": "usage",
            "data": {
                "groups": [
                    {
                        "name": "Gemini Models",
                        "buckets": [
                            {
                                "id": "gemini-weekly",
                                "name": "Weekly Limit Remaining",
                                "window": "weekly",
                                "remaining_fraction": 0.2623,
                                "reset_time": "2026-12-19T04:37:06Z",
                                "description": "You have used some of your weekly limit.",
                            }
                        ],
                    }
                ]
            },
        },
    }
)


def test_parse_usage_success() -> None:
    result = antigravity.parse_usage(SUCCESS_TEXT)
    assert result.active is True
    assert len(result.quotas) == 1
    quota = result.quotas[0]
    assert quota.kind == "weekly"
    assert quota.remaining_percent == pytest.approx(26.2, abs=0.05)
    assert quota.resets_at == datetime(2026, 12, 19, 4, 37, 6, tzinfo=timezone.utc)
    assert result.note is None


def test_parse_usage_multiple_groups() -> None:
    payload = json.loads(SUCCESS_TEXT)
    groups = payload["command"]["data"]["groups"]
    groups.append(
        {
            "name": "Claude Models",
            "buckets": [
                {
                    "window": "weekly",
                    "remaining_fraction": 0.5,
                    "reset_time": "2026-12-18T00:00:00Z",
                }
            ],
        }
    )
    result = antigravity.parse_usage(json.dumps(payload))
    assert result.active is True
    assert [q.remaining_percent for q in result.quotas] == pytest.approx([26.2, 50.0], abs=0.05)
    assert "Gemini Models" in (result.note or "")
    assert "Claude Models" in (result.note or "")


def test_parse_usage_failure_status() -> None:
    payload = {"status": "ERROR", "response": "not logged in"}
    result = antigravity.parse_usage(json.dumps(payload))
    assert result.active is None
    assert "not logged in" in (result.note or "")
    assert result.quotas == []


def test_parse_usage_invalid_json() -> None:
    result = antigravity.parse_usage("not json")
    assert result.active is None
    assert "invalid JSON" in (result.note or "")


def test_parse_usage_without_windows() -> None:
    result = antigravity.parse_usage(json.dumps({"status": "SUCCESS", "command": {}}))
    assert result.active is None
    assert result.note is not None


def test_find_executable_env_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = tmp_path / "agy"
    fake.write_text("", encoding="utf-8")
    monkeypatch.setenv(antigravity.EXECUTABLE_ENV, str(fake))
    assert antigravity.find_executable(tmp_path) == str(fake)


def test_fetch_quota_missing_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(antigravity, "find_executable", lambda home=None: None)
    result = antigravity.fetch_quota()
    assert result.active is None
    assert "not found" in (result.note or "")


def test_fetch_quota_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(executable: str, timeout: float) -> None:
        raise subprocess.TimeoutExpired(executable, timeout)

    monkeypatch.setattr(antigravity, "find_executable", lambda home=None: "agy")
    monkeypatch.setattr(antigravity, "_run", boom)
    result = antigravity.fetch_quota()
    assert result.active is None
    assert "timed out" in (result.note or "")


def test_fetch_quota_nonzero_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(executable: str, timeout: float) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess([executable], 1, "", "boom\n")

    monkeypatch.setattr(antigravity, "find_executable", lambda home=None: "agy")
    monkeypatch.setattr(antigravity, "_run", fake_run)
    result = antigravity.fetch_quota()
    assert result.active is None
    assert "boom" in (result.note or "")


# --- token usage from the conversation stores ----------------------------


def _varint(value: int) -> bytes:
    encoded = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            encoded.append(byte | 0x80)
        else:
            encoded.append(byte)
            return bytes(encoded)


def _tag(number: int, wire: int) -> bytes:
    return _varint((number << 3) | wire)


def _int_field(number: int, value: int) -> bytes:
    return _tag(number, 0) + _varint(value)


def _bytes_field(number: int, payload: bytes) -> bytes:
    return _tag(number, 2) + _varint(len(payload)) + payload


def _generation_blob(
    seconds: int = 1_797_000_000, model: str = "Gemini 4 Hydrogen (High)"
) -> bytes:
    counters = b"".join(
        [
            _int_field(1, 1525),
            _int_field(2, 15_499),
            _int_field(3, 22),
            _int_field(5, 900),
            _int_field(9, 20),
        ]
    )
    generation = b"".join(
        [
            _bytes_field(4, counters),
            _bytes_field(19, b"gemini-4-hydrogen"),
            _bytes_field(21, model.encode()),
        ]
    )
    return _bytes_field(1, generation)


def _step_blob(seconds: int, nanos: int = 0) -> bytes:
    stamp = _int_field(1, seconds) + _int_field(2, nanos)
    return _bytes_field(1, stamp)


def _write_store(home: Path, rows: list[tuple[int, bytes, bytes | None]]) -> Path:
    directory = paths.antigravity_cli_dir(home) / "conversations"
    directory.mkdir(parents=True)
    db_path = directory / "conversation.db"
    connection = sqlite3.connect(db_path)
    try:
        connection.execute("CREATE TABLE steps (idx INTEGER, metadata BLOB)")
        connection.execute(
            "CREATE TABLE gen_metadata (idx INTEGER, data BLOB, size INTEGER NOT NULL DEFAULT 0)"
        )
        for idx, data, metadata in rows:
            connection.execute("INSERT INTO steps VALUES (?, ?)", (idx, metadata))
            connection.execute("INSERT INTO gen_metadata (idx, data) VALUES (?, ?)", (idx, data))
        connection.commit()
    finally:
        connection.close()
    return db_path


def test_iter_usage_parses_generation(tmp_path: Path) -> None:
    stamp = 1_797_000_000
    _write_store(tmp_path, [(0, _generation_blob(stamp), _step_blob(stamp))])
    records = list(antigravity.iter_usage(tmp_path))
    assert len(records) == 1
    record = records[0]
    assert record.source == "antigravity"
    assert record.plan_id == "antigravity"
    assert record.model == "Gemini 4 Hydrogen (High)"
    assert record.input_tokens == 15_499
    assert record.output_tokens == 22
    assert record.reasoning_tokens == 20
    assert record.cache_read_tokens == 900
    assert record.requests == 1
    assert record.date == datetime.fromtimestamp(stamp, tz=timezone.utc).date()


def test_iter_usage_skips_old_days(tmp_path: Path) -> None:
    old = 1_700_000_000
    _write_store(tmp_path, [(0, _generation_blob(old), _step_blob(old))])
    since = datetime.now(tz=timezone.utc).date()
    assert list(antigravity.iter_usage(tmp_path, since)) == []


def test_iter_usage_ignores_unknown_blobs(tmp_path: Path) -> None:
    _write_store(tmp_path, [(0, b"\xff\xff\xff", None)])
    assert list(antigravity.iter_usage(tmp_path)) == []


def test_iter_usage_without_directory(tmp_path: Path) -> None:
    assert list(antigravity.iter_usage(tmp_path)) == []


def test_missing_timestamp_falls_back_to_unknown_day(tmp_path: Path) -> None:
    _write_store(tmp_path, [(0, _generation_blob(), None)])
    records = list(antigravity.iter_usage(tmp_path))
    assert len(records) == 1
    assert records[0].date == date.min
