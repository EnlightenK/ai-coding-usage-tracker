"""Tests for Qoder CLI credit snapshots read from the CLI's run logs."""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from conftest import write_json
from rich.console import Console
from typer.testing import CliRunner

from ai_coding_usage_tracker import cli, config
from ai_coding_usage_tracker.cli import app
from ai_coding_usage_tracker.discovery import discover_plans
from ai_coding_usage_tracker.providers import qoder
from ai_coding_usage_tracker.tracker import collect_statuses

runner = CliRunner()


@pytest.fixture
def wide_console(monkeypatch: pytest.MonkeyPatch) -> None:
    """Render tables wide enough that no cell wraps."""
    monkeypatch.setattr(cli, "console", Console(color_system=None, width=400))


# A free-account response as qodercli 1.1.82 logs it (ids redacted).
FREE_PAYLOAD = {
    "userId": "user-1",
    "userType": "personal_standard",
    "usageType": "credits",
    "totalUsagePercentage": 0.91,
    "isQuotaExceeded": False,
    "expiresAt": 253402214400000,
    "upgradeUrl": "https://qoder.com.cn/pricing?client=qoder",
    "outerProviders": [],
    "userQuota": {"total": 0, "used": 0, "remaining": 0, "percentage": 0, "unit": "credits"},
    "addOnQuota": {
        "total": 2300,
        "used": 2100,
        "remaining": 200,
        "percentage": 0.91,
        "unit": "credits",
    },
    "isPlanQuotaProrated": False,
}


def _stamp(moment: datetime) -> str:
    return moment.astimezone(timezone(timedelta(hours=8))).isoformat(timespec="milliseconds")


def log_line(moment: datetime, payload: dict, host: str = "https://gateway.qoder.com.cn") -> str:
    return (
        f"{_stamp(moment)} INFO  debug.message [qoderApi] GET "
        f"{host}/api/v2/quota/usage response: {json.dumps(payload)}"
    )


def write_run(home: Path, plan_id: str, name: str, lines: list[str], mtime: float | None = None):
    path = qoder.runs_dir(home, plan_id) / name / "qodercli.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def login(home: Path, plan_id: str) -> None:
    write_json(qoder.status_file(home, plan_id), {"logged_in": True, "product": "qoder"})


def test_parse_log_line_reads_timestamp_and_payload() -> None:
    moment = datetime(2026, 11, 4, 15, 31, 2, tzinfo=timezone.utc)
    snapshot = qoder.parse_log_line(log_line(moment, FREE_PAYLOAD).encode())
    assert snapshot is not None
    assert snapshot.captured_at == moment
    assert snapshot.payload["addOnQuota"]["used"] == 2100


@pytest.mark.parametrize(
    "line",
    [
        b"2026-11-04T23:31:02.040+08:00 INFO [qoder-server-request] <-- path=/api/v2/quota/usage",
        b"not-a-time INFO GET x/api/v2/quota/usage response: {}",
        b"2026-11-04T23:31:02.040+08:00 INFO GET x/api/v2/quota/usage response: {broken",
        b"2026-11-04T23:31:02.040+08:00 INFO GET x/api/v2/quota/usage response: [1, 2]",
    ],
)
def test_parse_log_line_rejects_unusable_lines(line: bytes) -> None:
    assert qoder.parse_log_line(line) is None


def test_parse_free_account_shows_only_the_add_on_pool() -> None:
    quota = qoder.parse_quota_usage(FREE_PAYLOAD)
    assert quota.active is True
    assert [q.kind for q in quota.quotas] == ["credits:add-on"]
    add_on = quota.quotas[0]
    assert (add_on.used, add_on.total) == (2100, 2300)
    assert add_on.remaining_percent == pytest.approx(100 - 2100 / 2300 * 100)
    assert add_on.resets_at is None
    assert quota.subscription is not None
    assert quota.subscription.plan_type == "free"
    # The year-9999 sentinel is not an end date.
    assert quota.subscription.valid_until is None
    assert quota.subscription.days_left is None


def test_parse_paid_plan_with_org_and_packages() -> None:
    now = datetime(2026, 11, 1, tzinfo=timezone.utc)
    expires = now + timedelta(days=10)
    payload = {
        **FREE_PAYLOAD,
        "expiresAt": int(expires.timestamp() * 1000),
        "userQuota": {"total": 1000, "used": 250, "remaining": 750},
        "orgResourcePackage": {"total": 0, "used": 40, "remaining": 60},
        "dedicatedResourcePackages": [
            {"id": "p1", "total": 4000, "used": 0, "available": True},
            {"id": "p2", "total": 500, "used": 500, "available": False},
        ],
    }
    quota = qoder.parse_quota_usage(payload, now=now)
    by_kind = {q.kind: q for q in quota.quotas}
    assert list(by_kind) == ["credits:plan", "credits:add-on", "credits:org", "credits:package"]
    assert by_kind["credits:plan"].remaining_percent == 75.0
    # The org pool is sized as used + remaining, as qodercli renders it.
    assert (by_kind["credits:org"].used, by_kind["credits:org"].total) == (40, 100)
    assert by_kind["credits:package"].remaining_percent == 100.0
    assert quota.subscription is not None
    assert quota.subscription.plan_type is None
    assert quota.subscription.days_left == pytest.approx(10)


def test_parse_exhausted_credits_marks_plan_inactive() -> None:
    quota = qoder.parse_quota_usage({**FREE_PAYLOAD, "isQuotaExceeded": True})
    assert quota.active is False
    assert quota.note == "credits exhausted"


def test_parse_ignores_malformed_pools() -> None:
    payload = {"userQuota": "x", "addOnQuota": {"total": True, "used": 1}, "isQuotaExceeded": 0}
    quota = qoder.parse_quota_usage(payload)
    assert quota.quotas == []
    assert quota.note == "no credit pools in the logged quota response"


def test_last_line_found_across_small_chunks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The backwards reader must stitch lines split across chunk boundaries."""
    monkeypatch.setattr(qoder, "_CHUNK", 16)
    old = datetime(2026, 11, 4, 10, tzinfo=timezone.utc)
    new = old + timedelta(hours=1)
    path = write_run(
        tmp_path,
        "qoder-cn",
        "run-1",
        [
            log_line(old, {**FREE_PAYLOAD, "addOnQuota": {"total": 2300, "used": 1}}),
            "x" * 100,
            log_line(new, FREE_PAYLOAD),
            "2026-11-04T19:00:00.000+08:00 INFO unrelated trailing line",
        ],
    )
    snapshot = qoder._last_snapshot_in(path)
    assert snapshot is not None
    assert snapshot.captured_at == new


def test_unparseable_last_line_falls_back_to_the_previous_one(tmp_path: Path) -> None:
    moment = datetime(2026, 11, 4, 10, tzinfo=timezone.utc)
    path = write_run(
        tmp_path,
        "qoder-cn",
        "run-1",
        [
            log_line(moment, FREE_PAYLOAD),
            "2026-11-04T19:00:00.000+08:00 INFO GET x/api/v2/quota/usage response: {cut",
        ],
    )
    snapshot = qoder._last_snapshot_in(path)
    assert snapshot is not None
    assert snapshot.captured_at == moment


def test_latest_snapshot_picks_newest_across_runs(tmp_path: Path) -> None:
    base = datetime.now(tz=timezone.utc) - timedelta(hours=3)
    write_run(
        tmp_path,
        "qoder-intl",
        "older",
        [log_line(base, {**FREE_PAYLOAD, "addOnQuota": {"total": 2300, "used": 5}})],
        mtime=(base + timedelta(minutes=1)).timestamp(),
    )
    write_run(
        tmp_path,
        "qoder-intl",
        "newer",
        [log_line(base + timedelta(hours=1), FREE_PAYLOAD)],
        mtime=(base + timedelta(hours=1, minutes=1)).timestamp(),
    )
    # The most recently written run (qodercli 1.1.83) logs no body at all.
    write_run(
        tmp_path,
        "qoder-intl",
        "newest-no-body",
        ["2026-11-04T23:30:30.872+08:00 INFO [qoder-server-request] --> /api/v2/quota/usage"],
    )
    snapshot = qoder.latest_snapshot(tmp_path, "qoder-intl")
    assert snapshot is not None
    assert snapshot.payload["addOnQuota"]["used"] == 2100
    assert qoder.latest_snapshot(tmp_path, "qoder-cn") is None


def test_stale_note_depends_on_age_and_installed_version(tmp_path: Path) -> None:
    fresh = datetime.now(tz=timezone.utc) - timedelta(minutes=5)
    old = datetime.now(tz=timezone.utc) - timedelta(hours=7)
    assert qoder.stale_note(tmp_path, "qoder-cn", fresh) is None
    assert qoder.stale_note(tmp_path, "qoder-cn", old) == "run /usage in qodercli to refresh"
    version = tmp_path / ".qoder-cn" / "bin" / "qoderclicn" / "version.txt"
    version.parent.mkdir(parents=True)
    version.write_text("1.1.83\n", encoding="utf-8")
    note = qoder.stale_note(tmp_path, "qoder-cn", old)
    assert note is not None and "1.1.83 no longer logs credits" in note
    # A CLI that no longer logs bodies freezes the balance at once, not after 6h.
    assert qoder.stale_note(tmp_path, "qoder-cn", fresh) == note
    assert "1.1.83 no longer logs credits" in qoder.missing_note(tmp_path, "qoder-cn")


def write_manifest(home: Path, plan_id: str, name: str, version: str) -> None:
    write_json(
        qoder.runs_dir(home, plan_id) / name / "manifest.json",
        {"cli_version": version, "argv": ["qodercli", "secret prompt"]},
    )


def test_persisted_snapshot_survives_bodiless_runs_and_log_cleanup(tmp_path: Path) -> None:
    """Once 1.1.83 runs pile up, the run holding the last body leaves any bounded
    scan (and may be cleaned up); the persisted copy must keep the balance."""
    now = datetime.now(tz=timezone.utc)
    source = write_run(
        tmp_path,
        "qoder-intl",
        "with-body",
        [log_line(now - timedelta(hours=2), FREE_PAYLOAD)],
        mtime=(now - timedelta(hours=2)).timestamp(),
    )
    assert qoder.latest_snapshot(tmp_path, "qoder-intl") is not None
    cached = json.loads(qoder.cache_file(tmp_path, "qoder-intl").read_text(encoding="utf-8"))
    # Only the numbers are kept: no account id, no URLs.
    assert "userId" not in cached["payload"]
    assert "upgradeUrl" not in cached["payload"]
    assert cached["payload"]["addOnQuota"] == {"total": 2300, "used": 2100, "remaining": 200}

    for index in range(qoder._MAX_RUN_FILES + 1):
        name = f"bodiless-{index:02d}"
        write_run(tmp_path, "qoder-intl", name, ["INFO [qoder-server-request] --> quota"])
        write_manifest(tmp_path, "qoder-intl", name, "1.1.83")
    source.unlink()
    snapshot = qoder.latest_snapshot(tmp_path, "qoder-intl")
    assert snapshot is not None
    assert snapshot.payload["addOnQuota"]["used"] == 2100
    assert qoder.parse_quota_usage(snapshot.payload).quotas[0].total == 2300


def test_newer_log_replaces_the_persisted_snapshot(tmp_path: Path) -> None:
    now = datetime.now(tz=timezone.utc)
    older = {**FREE_PAYLOAD, "addOnQuota": {"total": 2300, "used": 100}}
    write_run(tmp_path, "qoder-cn", "a", [log_line(now - timedelta(hours=1), older)])
    assert qoder.latest_snapshot(tmp_path, "qoder-cn").payload["addOnQuota"]["used"] == 100
    write_run(tmp_path, "qoder-cn", "b", [log_line(now, FREE_PAYLOAD)])
    assert qoder.latest_snapshot(tmp_path, "qoder-cn").payload["addOnQuota"]["used"] == 2100
    reloaded = qoder._load_cached(tmp_path, "qoder-cn")
    assert reloaded is not None and reloaded.payload["addOnQuota"]["used"] == 2100


def test_runs_from_a_cli_that_logs_no_bodies_are_skipped(tmp_path: Path) -> None:
    """A 1.1.83+ run is never read, even if a line happens to look like a body."""
    now = datetime.now(tz=timezone.utc)
    write_run(tmp_path, "qoder-cn", "new-cli", [log_line(now, FREE_PAYLOAD)])
    write_manifest(tmp_path, "qoder-cn", "new-cli", "1.1.83")
    assert qoder.latest_snapshot(tmp_path, "qoder-cn") is None
    write_manifest(tmp_path, "qoder-cn", "new-cli", "1.1.82")
    assert qoder.latest_snapshot(tmp_path, "qoder-cn") is not None


def test_discovery_uses_login_state_or_run_logs(tmp_path: Path) -> None:
    assert not [p for p in discover_plans(tmp_path) if p.plan_id.startswith("qoder")]
    login(tmp_path, "qoder-intl")
    write_run(tmp_path, "qoder-cn", "run-1", ["nothing yet"])
    found = {p.plan_id: p for p in discover_plans(tmp_path) if p.plan_id.startswith("qoder")}
    assert found["qoder-intl"].key_sources == ["~/.qoder/.qoder-app-status.json"]
    assert found["qoder-intl"].region == "Intl"
    assert found["qoder-cn"].key_sources == ["~/.qoder-cn/logs/runs"]
    assert found["qoder-cn"].region == "CN"
    assert found["qoder-cn"].api_key is None


def test_logged_out_state_file_alone_is_not_a_plan(tmp_path: Path) -> None:
    write_json(qoder.status_file(tmp_path, "qoder-cn"), {"logged_in": False})
    assert not [p for p in discover_plans(tmp_path) if p.plan_id == "qoder-cn"]


def test_status_reads_a_newer_snapshot_without_waiting_for_the_cache(tmp_path: Path) -> None:
    login(tmp_path, "qoder-cn")
    now = datetime.now(tz=timezone.utc)
    write_run(
        tmp_path,
        "qoder-cn",
        "run-1",
        [
            log_line(
                now - timedelta(minutes=10),
                {**FREE_PAYLOAD, "addOnQuota": {"total": 2300, "used": 1000}},
            )
        ],
    )
    first = next(s for s in collect_statuses(tmp_path) if s.plan_id == "qoder-cn")
    assert first.quotas[0].used == 1000
    assert first.quotas_source == qoder.SOURCE
    write_run(tmp_path, "qoder-cn", "run-2", [log_line(now, FREE_PAYLOAD)])
    second = next(s for s in collect_statuses(tmp_path) if s.plan_id == "qoder-cn")
    assert second.quotas[0].used == 2100
    assert "cached" not in (second.note or "")


def test_status_without_snapshot_explains_how_to_get_one(tmp_path: Path) -> None:
    login(tmp_path, "qoder-intl")
    status = next(s for s in collect_statuses(tmp_path) if s.plan_id == "qoder-intl")
    assert status.active is None
    assert status.quotas == []
    assert "run /usage in qodercli" in (status.note or "")


def test_status_table_shows_credits_column(tmp_path: Path, wide_console: None) -> None:
    login(tmp_path, "qoder-cn")
    write_run(
        tmp_path, "qoder-cn", "run-1", [log_line(datetime.now(tz=timezone.utc), FREE_PAYLOAD)]
    )
    result = runner.invoke(app, ["status", "--home", str(tmp_path)])
    assert result.exit_code == 0
    assert "Credits used" in result.output
    assert "add-on 91% used (2100/2300)" in result.output
    assert "credits as of" in result.output
    as_json = runner.invoke(app, ["status", "--json", "--home", str(tmp_path)])
    row = next(r for r in json.loads(as_json.output) if r["plan_id"] == "qoder-cn")
    assert row["quotas"][0]["used"] == 2100
    history = runner.invoke(app, ["history", "status", "--home", str(tmp_path)])
    assert "add-on 91% used (2100/2300)" in history.output


def test_status_table_hides_credits_column_without_credit_plans(
    home: Path, wide_console: None
) -> None:
    result = runner.invoke(app, ["status", "--home", str(home)])
    assert result.exit_code == 0
    assert "Credits used" not in result.output


def test_plan_add_refuses_an_api_key_for_qoder(tmp_path: Path) -> None:
    result = runner.invoke(app, ["plan", "add", "qoder-cn", "--api-key", "k"])
    assert result.exit_code == 2
    assert "--from-scan" in result.output
    assert config.manual_keys(tmp_path) == {}


def test_plan_add_from_scan_enables_qoder_without_storing_anything(tmp_path: Path) -> None:
    login(tmp_path, "qoder-cn")
    assert runner.invoke(app, ["plan", "disable", "qoder-cn"]).exit_code == 0
    result = runner.invoke(app, ["plan", "add", "qoder-cn", "--from-scan"])
    assert result.exit_code == 0
    assert "nothing to store" in result.output
    assert "qoder-cn" not in config.disabled_plans(tmp_path)
    assert config.manual_keys(tmp_path) == {}
