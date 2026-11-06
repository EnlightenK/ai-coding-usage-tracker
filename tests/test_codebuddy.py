"""Tests for CodeBuddy Code transcripts: token usage and the status row."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
from conftest import write_json
from rich.console import Console
from typer.testing import CliRunner

from ai_coding_usage_tracker import cli
from ai_coding_usage_tracker.cli import app
from ai_coding_usage_tracker.discovery import discover_plans
from ai_coding_usage_tracker.providers import codebuddy
from ai_coding_usage_tracker.tracker import collect_statuses
from ai_coding_usage_tracker.usage import collect_usage

runner = CliRunner()

TODAY = datetime.now(tz=timezone.utc).date()
PROJECT = "c-Users-Test-project"


def _ms(day: date, hour: int = 12) -> int:
    return (
        int(
            datetime.combine(day, datetime.min.time(), tzinfo=timezone.utc).timestamp()
            + hour * 3600
        )
        * 1000
    )


def step(
    record_id: str,
    day: date,
    *,
    kind: str = "function_call",
    model: str = "deepseek-v4.1-flash",
    usage: dict | None = None,
) -> dict:
    """One transcript record, shaped like a real CodeBuddy model step."""
    payload = {
        "id": record_id,
        "type": kind,
        "timestamp": _ms(day),
        "providerData": {"model": model, "requestModelName": model.upper(), "stepSeq": 1},
        "message": {},
    }
    if usage is not None:
        payload["message"]["usage"] = usage
    return payload


def write_transcript(home: Path, records: list[dict], name: str = "session.jsonl") -> Path:
    path = home / ".codebuddy" / "projects" / PROJECT / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
    return path


@pytest.fixture
def wide_console(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "console", Console(color_system=None, width=400))


def test_iter_usage_reads_every_model_step(home: Path) -> None:
    write_transcript(
        home,
        [
            step(
                "a",
                TODAY,
                usage={"input_tokens": 100, "output_tokens": 10, "cache_read_input_tokens": 40},
            ),
            step(
                "b",
                TODAY,
                kind="message",
                model="hy4-free",
                usage={"input_tokens": 200, "output_tokens": 20},
            ),
            # No usage block: a file edit or a session marker, not a model call.
            step("c", TODAY, kind="file-history-snapshot"),
        ],
    )
    records = list(codebuddy.iter_usage(home))
    assert len(records) == 2
    first = records[0]
    assert (first.plan_id, first.source, first.model) == (
        "codebuddy",
        "codebuddy",
        "deepseek-v4.1-flash",
    )
    assert (first.input_tokens, first.output_tokens, first.cache_read_tokens) == (100, 10, 40)
    assert first.requests == 1
    assert records[1].model == "hy4-free"


def test_duplicate_records_are_counted_once(home: Path) -> None:
    """A resumed session can be appended twice; the record id is the guard."""
    record = step("same", TODAY, usage={"input_tokens": 5, "output_tokens": 1})
    write_transcript(home, [record, record], name="one.jsonl")
    write_transcript(home, [record], name="two.jsonl")
    assert len(list(codebuddy.iter_usage(home))) == 1


def test_since_filters_old_steps(home: Path) -> None:
    old = TODAY - timedelta(days=10)
    write_transcript(
        home,
        [
            step("old", old, usage={"input_tokens": 7, "output_tokens": 1}),
            step("new", TODAY, usage={"input_tokens": 9, "output_tokens": 1}),
        ],
    )
    records = list(codebuddy.iter_usage(home, since=TODAY - timedelta(days=1)))
    assert [r.input_tokens for r in records] == [9]


def test_collect_usage_aggregates_by_day_and_model(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PLANTRACK_HOME", str(home))
    write_transcript(
        home,
        [
            step("a", TODAY, usage={"input_tokens": 100, "output_tokens": 10}),
            step("b", TODAY, usage={"input_tokens": 50, "output_tokens": 5}),
            step("c", TODAY, model="hy4-free", usage={"input_tokens": 1, "output_tokens": 1}),
        ],
    )
    rows = {r.model: r for r in collect_usage(home, days=2) if r.plan_id == "codebuddy"}
    flash = rows["deepseek-v4.1-flash"]
    assert (flash.input_tokens, flash.output_tokens, flash.requests) == (150, 15, 2)
    assert rows["hy4-free"].input_tokens == 1


def test_missing_projects_dir_yields_nothing(home: Path) -> None:
    assert list(codebuddy.iter_usage(home)) == []


def test_plan_is_discovered_from_the_projects_dir(home: Path) -> None:
    write_transcript(home, [step("a", TODAY, usage={"input_tokens": 1, "output_tokens": 1})])
    plan = {p.plan_id: p for p in discover_plans(home)}["codebuddy"]
    assert plan.auth_kind == "local"
    assert plan.key_sources == ["~/.codebuddy/projects"]


def test_status_row_explains_that_there_is_no_quota(
    home: Path, monkeypatch: pytest.MonkeyPatch, wide_console: None
) -> None:
    write_transcript(home, [step("a", TODAY, usage={"input_tokens": 1, "output_tokens": 1})])
    payload = collect_statuses(home)
    row = next(s for s in payload if s.plan_id == "codebuddy")
    assert row.quotas == []
    assert row.active is None
    assert row.note == "usage only; CodeBuddy reports no quota locally"

    monkeypatch.setenv("PLANTRACK_HOME", str(home))
    result = runner.invoke(app, ["status"])
    assert result.exit_code == 0
    assert "CodeBuddy Code (Tencent)" in result.output


def test_usage_command_filters_by_plan(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write_transcript(home, [step("a", TODAY, usage={"input_tokens": 1234, "output_tokens": 10})])
    monkeypatch.setenv("PLANTRACK_HOME", str(home))
    payload = json.loads(runner.invoke(app, ["usage", "--plan", "codebuddy", "--json"]).output)
    assert [row["plan_id"] for row in payload] == ["codebuddy"]
    assert payload[0]["input_tokens"] == 1234


def test_profile_is_not_needed_for_discovery(home: Path) -> None:
    """A transcript alone is enough - no login file, no key, no network."""
    write_json(home / ".codebuddy" / "user-state.json", {"numStartups": 1})
    assert not any(p.plan_id == "codebuddy" for p in discover_plans(home))


def test_from_scan_tracks_the_plan_without_storing_a_key(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """There is no key to copy: an empty one must not land in the config."""
    from ai_coding_usage_tracker import config

    write_transcript(home, [step("a", TODAY, usage={"input_tokens": 1, "output_tokens": 1})])
    monkeypatch.setenv("PLANTRACK_HOME", str(home))
    result = runner.invoke(app, ["plan", "add", "codebuddy", "--from-scan"])
    assert result.exit_code == 0
    assert "CodeBuddy Code (Tencent)" in result.output
    assert "~/.codebuddy/projects" in result.output
    assert "codebuddy" not in config.manual_keys(home)
