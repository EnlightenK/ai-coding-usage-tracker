"""Tests for the Volcano Engine Ark subscription provider (through ArkCLI)."""

from __future__ import annotations

import copy
import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest
from conftest import REAL_FETCH_VOLCANO, write_json
from rich.console import Console
from typer.testing import CliRunner

from ai_coding_usage_tracker import cli
from ai_coding_usage_tracker.cli import app
from ai_coding_usage_tracker.discovery import discover_plans
from ai_coding_usage_tracker.models import QuotaWindow, SubscriptionInfo
from ai_coding_usage_tracker.providers import opencode, volcano
from ai_coding_usage_tracker.scan import collect_scan
from ai_coding_usage_tracker.tracker import collect_statuses

NOW = datetime(2026, 12, 25, 8, 0, tzinfo=timezone.utc)

USAGE_PAYLOAD = {
    "viewer": {"auth_method": "sso", "profile": "agent-plan_cn-beijing_personal"},
    "items": [
        {
            "product": "agent-plan",
            "edition": "personal",
            "tier": "small",
            "subscribed": True,
            "has_developer_reward": False,
            "periods": [
                {
                    "label": "5h",
                    "used": 25.7353,
                    "total": 2000,
                    "percent": 1.286765,
                    "reset_at": "2026-12-25T21:38:12+08:00",
                },
                {
                    "label": "weekly",
                    "used": 457.0915,
                    "total": 7000,
                    "percent": 6.529878571428571,
                    "reset_at": "2026-12-28T00:00:00+08:00",
                },
                {
                    "label": "monthly",
                    "used": 457.0915,
                    "total": 20000,
                    "percent": 2.2854574999999997,
                    "reset_at": "2027-01-24T23:59:59+08:00",
                },
            ],
        }
    ],
}

PLANS_PAYLOAD = {
    "plans": [
        {
            "key": "agent-plan",
            "name": "Agent Plan",
            "scope": "personal",
            "tier": "small",
            "status": "Running",
            "expires_at": "2027-01-24T15:59:59Z",
        }
    ]
}

USAGE_TEXT = json.dumps(USAGE_PAYLOAD)
PLANS_TEXT = json.dumps(PLANS_PAYLOAD)


def _write_arkcli_config(home: Path, plan_type: str = "agent-plan") -> None:
    path = home / ".arkcli" / "config.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "default_profile: p\n"
        "profiles:\n"
        "  p:\n"
        "    tenant: volc\n"
        "    region: cn-beijing\n"
        f"    type: {plan_type}\n",
        encoding="utf-8",
    )


def _completed(stdout: str = "", returncode: int = 0, stderr: str = ""):
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


# --- parsing ----------------------------------------------------------------


def test_parse_status_with_plan_metadata() -> None:
    status = volcano.parse_status(USAGE_TEXT, PLANS_TEXT, now=NOW)
    assert status.active is True
    assert [q.kind for q in status.quotas] == ["5h", "weekly", "monthly"]
    quotas = {q.kind: q for q in status.quotas}
    assert quotas["5h"].remaining_percent == pytest.approx(98.713235)
    assert quotas["5h"].used == pytest.approx(25.7353)
    assert quotas["5h"].total == 2000
    assert quotas["5h"].resets_at == datetime.fromisoformat("2026-12-25T21:38:12+08:00")
    assert quotas["weekly"].remaining_percent == pytest.approx(93.470121, abs=1e-5)
    assert quotas["monthly"].remaining_percent == pytest.approx(97.714542, abs=1e-5)
    assert status.subscription is not None
    assert status.subscription.plan_type == "Agent Plan small"
    assert status.subscription.status == "Running"
    assert status.subscription.source == "arkcli"
    assert status.subscription.valid_until == datetime(2027, 1, 24, 15, 59, 59, tzinfo=timezone.utc)
    expected_days = (status.subscription.valid_until - NOW).total_seconds() / 86400
    assert status.subscription.days_left == pytest.approx(expected_days)
    assert status.note is None


def test_parse_status_coding_plan_percent_only() -> None:
    payload = {
        "items": [
            {
                "product": "coding-plan",
                "edition": "personal",
                "tier": "pro",
                "subscribed": True,
                "periods": [
                    {"label": "session", "percent": 40},
                    {"label": "weekly", "percent": 20},
                    {"label": "monthly", "percent": 10},
                ],
            }
        ]
    }
    status = volcano.parse_status(json.dumps(payload))
    assert status.active is True
    assert [q.kind for q in status.quotas] == ["session", "weekly", "monthly"]
    assert status.quotas[0].remaining_percent == pytest.approx(60.0)
    assert status.quotas[0].used is None
    assert status.quotas[0].total is None
    assert status.subscription is not None
    assert status.subscription.plan_type == "Coding Plan pro"


def test_parse_status_no_subscription() -> None:
    payload = {"items": [{"product": "agent-plan", "subscribed": False, "periods": []}]}
    status = volcano.parse_status(json.dumps(payload))
    assert status.active is False
    assert status.quotas == []
    assert status.subscription is None
    assert "no active Volcano Ark subscription" in (status.note or "")


def test_parse_status_prefers_agent_plan_and_notes_others() -> None:
    payload = copy.deepcopy(USAGE_PAYLOAD)
    payload["items"].append(
        {
            "product": "coding-plan",
            "edition": "personal",
            "tier": "pro",
            "subscribed": True,
            "periods": [{"label": "session", "percent": 10}],
        }
    )
    status = volcano.parse_status(json.dumps(payload))
    assert status.subscription is not None
    assert status.subscription.plan_type == "Agent Plan small"
    assert [q.kind for q in status.quotas] == ["5h", "weekly", "monthly"]
    assert "also active: Coding Plan pro" in (status.note or "")


def test_parse_status_reports_item_errors_and_reward() -> None:
    payload = copy.deepcopy(USAGE_PAYLOAD)
    payload["items"][0]["has_developer_reward"] = True
    payload["items"][0]["error"] = "AccessDenied"
    status = volcano.parse_status(json.dumps(payload))
    assert "agent-plan: AccessDenied" in (status.note or "")
    assert "developer reward quota included" in (status.note or "")


def test_parse_status_subscription_missing_periods() -> None:
    payload = {
        "items": [{"product": "agent-plan", "tier": "small", "subscribed": True, "periods": []}]
    }
    status = volcano.parse_status(json.dumps(payload))
    assert status.active is True
    assert status.quotas == []
    assert "no quota periods returned" in (status.note or "")


def test_parse_status_expired_subscription_is_inactive() -> None:
    plans = {
        "plans": [
            {
                "key": "agent-plan",
                "scope": "personal",
                "tier": "small",
                "status": "Expired",
                "expires_at": "2026-01-01T00:00:00Z",
            }
        ]
    }
    status = volcano.parse_status(USAGE_TEXT, json.dumps(plans), now=NOW)
    assert status.active is False
    assert status.subscription is not None
    assert status.subscription.status == "Expired"
    assert "subscription status: Expired" in (status.note or "")


def test_parse_status_invalid_plans_keeps_quotas() -> None:
    status = volcano.parse_status(USAGE_TEXT, "not json")
    assert status.active is True
    assert len(status.quotas) == 3
    assert "subscription state unavailable: invalid JSON" in (status.note or "")


def test_parse_status_invalid_usage_json() -> None:
    status = volcano.parse_status("not json")
    assert status.active is None
    assert "invalid JSON" in (status.note or "")


def test_parse_status_unexpected_payloads() -> None:
    for text in ("[]", "{}", json.dumps({"items": "nope"})):
        status = volcano.parse_status(text)
        assert status.active is None
        assert status.note is not None


# --- discovery / profile detection -----------------------------------------


def test_has_plan_profile_only_matches_subscription_profiles(tmp_path: Path) -> None:
    assert volcano.has_plan_profile(tmp_path) is False
    _write_arkcli_config(tmp_path, "platform")
    assert volcano.has_plan_profile(tmp_path) is False
    for plan_type in ("agent-plan", "coding-plan", "agent-plan-team", "coding-plan-team"):
        _write_arkcli_config(tmp_path, plan_type)
        assert volcano.has_plan_profile(tmp_path) is True, plan_type


def test_discovers_volcano_plan(tmp_path: Path) -> None:
    _write_arkcli_config(tmp_path)
    plans = {p.plan_id: p for p in discover_plans(tmp_path)}
    assert plans["volcano"].name == "Volcano Ark (Volcano Engine)"
    assert plans["volcano"].provider == "Volcano Engine"
    assert plans["volcano"].auth_kind == "oauth"
    assert plans["volcano"].key_sources == ["~/.arkcli/config.yaml"]


def test_platform_only_profile_is_not_discovered(tmp_path: Path) -> None:
    _write_arkcli_config(tmp_path, "platform")
    assert "volcano" not in {p.plan_id for p in discover_plans(tmp_path)}


def test_find_executable_env_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = tmp_path / "arkcli"
    fake.write_text("", encoding="utf-8")
    monkeypatch.setenv(volcano.EXECUTABLE_ENV, str(fake))
    assert volcano.find_executable(tmp_path) == str(fake)


def test_child_env_does_not_leak_plantrack_secrets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PLANTRACK_CLAUDE_SESSION_KEY", "secret")
    env = volcano._child_env()
    assert env["ARKCLI_NO_UPDATE_NOTIFIER"] == "1"
    assert "PLANTRACK_CLAUDE_SESSION_KEY" not in env


# --- fetch_status -----------------------------------------------------------


def test_fetch_status_missing_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(volcano, "find_executable", lambda home=None: None)
    result = REAL_FETCH_VOLCANO(tmp_path)
    assert result.active is None
    assert "arkcli not found" in (result.note or "")


def test_fetch_status_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(volcano, "find_executable", lambda home=None: "arkcli")
    monkeypatch.setattr(
        volcano,
        "_run_commands",
        lambda executable, timeout: [
            (None, f"timed out after {timeout:.0f}s"),
            (None, f"timed out after {timeout:.0f}s"),
        ],
    )
    result = REAL_FETCH_VOLCANO(tmp_path, timeout=5.0)
    assert result.active is None
    assert "timed out after 5s" in (result.note or "")


def test_fetch_status_nonzero_exit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(volcano, "find_executable", lambda home=None: "arkcli")
    monkeypatch.setattr(
        volcano,
        "_run_commands",
        lambda executable, timeout: [
            (_completed(returncode=1, stderr="boom\n"), None),
            (None, None),
        ],
    )
    result = REAL_FETCH_VOLCANO(tmp_path)
    assert result.active is None
    assert "arkcli usage plan failed: boom" in (result.note or "")


def test_fetch_status_success(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(volcano, "find_executable", lambda home=None: "arkcli")
    monkeypatch.setattr(
        volcano,
        "_run_commands",
        lambda executable, timeout: [
            (_completed(USAGE_TEXT), None),
            (_completed(PLANS_TEXT), None),
        ],
    )
    result = REAL_FETCH_VOLCANO(tmp_path, now=NOW)
    assert result.active is True
    assert len(result.quotas) == 3
    assert result.subscription is not None
    assert result.subscription.plan_type == "Agent Plan small"


def test_fetch_status_plans_failure_keeps_quotas(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(volcano, "find_executable", lambda home=None: "arkcli")
    monkeypatch.setattr(
        volcano,
        "_run_commands",
        lambda executable, timeout: [
            (_completed(USAGE_TEXT), None),
            (_completed(returncode=1, stderr="auth expired\n"), None),
        ],
    )
    result = REAL_FETCH_VOLCANO(tmp_path, now=NOW)
    assert result.active is True
    assert len(result.quotas) == 3
    assert "subscription state unavailable: auth expired" in (result.note or "")


# --- tracker / CLI / scan / OpenCode attribution ---------------------------


def test_tracker_volcano_status(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_arkcli_config(home)
    monkeypatch.setattr(
        volcano,
        "fetch_status",
        lambda home=None, **_: volcano.VolcanoStatus(
            active=True,
            quotas=[
                QuotaWindow(kind="5h", remaining_percent=98.7, resets_at=None),
                QuotaWindow(kind="weekly", remaining_percent=93.5, resets_at=None),
                QuotaWindow(kind="monthly", remaining_percent=97.7, resets_at=None),
            ],
            subscription=SubscriptionInfo(
                plan_type="Agent Plan small",
                valid_until=None,
                days_left=None,
                status="Running",
                source="arkcli",
            ),
        ),
    )
    statuses = {status.plan_id: status for status in collect_statuses(home)}
    row = statuses["volcano"]
    assert row.active is True
    assert [q.kind for q in row.quotas] == ["5h", "weekly", "monthly"]
    assert row.subscription is not None
    assert row.subscription.plan_type == "Agent Plan small"


def test_status_table_shows_volcano_monthly_column(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_arkcli_config(home)
    monkeypatch.setattr(cli, "console", Console(color_system=None, width=400))
    monkeypatch.setattr(
        volcano,
        "fetch_status",
        lambda home=None, **_: volcano.VolcanoStatus(
            active=True,
            quotas=[
                QuotaWindow(kind="5h", remaining_percent=98.7, resets_at=None),
                QuotaWindow(kind="weekly", remaining_percent=93.5, resets_at=None),
                QuotaWindow(kind="monthly", remaining_percent=97.7, resets_at=None),
            ],
            subscription=SubscriptionInfo(
                plan_type="Agent Plan small",
                valid_until=None,
                days_left=None,
                status="Running",
                source="arkcli",
            ),
        ),
    )
    result = CliRunner().invoke(app, ["status"])
    assert result.exit_code == 0
    assert "Volcano Ark (Volcano Engine)" in result.output
    assert "Monthly used" in result.output


def test_scan_reports_volcano_config(tmp_path: Path) -> None:
    _write_arkcli_config(tmp_path)
    files, _logs, plans = collect_scan(tmp_path)
    assert any(entry.label == "Volcano Ark CLI config" and entry.found for entry in files)
    assert "volcano" in {p.plan_id for p in plans}


def test_opencode_volcengine_plan_provider_maps_to_volcano(tmp_path: Path) -> None:
    created_ms = int(datetime.now(tz=timezone.utc).timestamp() * 1000)
    write_json(
        tmp_path
        / ".local"
        / "share"
        / "opencode"
        / "storage"
        / "message"
        / "ses_1"
        / "msg_volc.json",
        {
            "id": "msg_volc",
            "role": "assistant",
            "time": {"created": created_ms},
            "model": {"providerID": "volcengine-agent-plan", "modelID": "doubao-seed-evolving"},
        },
    )
    write_json(
        tmp_path
        / ".local"
        / "share"
        / "opencode"
        / "storage"
        / "part"
        / "msg_volc"
        / "part_1.json",
        {
            "id": "part_1",
            "messageID": "msg_volc",
            "type": "step-finish",
            "tokens": {"input": 100, "output": 20},
        },
    )
    records = list(opencode.iter_usage(tmp_path))
    assert len(records) == 1
    assert records[0].plan_id == "volcano"
    assert records[0].model == "doubao-seed-evolving"
