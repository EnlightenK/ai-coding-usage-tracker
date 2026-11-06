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
    assert row.note == ("usage only; add plan-credits-auth in ~/.codebuddy for a credit balance")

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


# --- credit balance (opt-in, via the billing endpoint) ------------------------


SUMMARY = {
    "code": 0,
    "msg": "OK",
    "data": {
        "Packages": [
            {
                "PackageCode": "TCACA_code_007_abc",
                "CycleTotalCapacity": "2775",
                "CycleRemainCapacity": "2775",
                "CycleUsedCapacity": "0",
                "CycleFrozenCapacity": "0",
                "CapacityUnit": "credits",
                "TotalCount": 42,
            }
        ],
        "TotalCredits": "3511.97000027",
        "SubscriptionPackageName": "体验版",
        "IsPaidUser": False,
        "CreditGroups": [
            {
                "Kind": "plan_base",
                "Name": "套餐基础积分",
                "CycleTotalCapacity": "500",
                "CycleRemainCapacity": "500",
                "CycleUsedCapacity": "0",
                "CycleFrozenCapacity": "0",
                "CapacityUnit": "credits",
                "TotalCount": 1,
            }
        ],
    },
}


def write_auth(home: Path, line: str) -> None:
    path = home / ".codebuddy" / "plan-credits-auth"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(line + "\n", encoding="utf-8")


def test_parse_credits_reads_groups_and_packages() -> None:
    balance = codebuddy.parse_credits(SUMMARY)
    assert balance is not None
    assert balance.plan_name == "体验版"
    assert [(p.label, p.used, p.total) for p in balance.pools] == [
        ("plan_base", 0.0, 500.0),
        ("package", 0.0, 2775.0),
    ]


def test_parse_credits_handles_decimal_strings() -> None:
    payload = {
        "data": {
            "CreditGroups": [
                {"Kind": "plan_base", "CycleTotalCapacity": "500", "CycleUsedCapacity": "125.5"}
            ]
        }
    }
    balance = codebuddy.parse_credits(payload)
    assert balance is not None
    assert balance.pools[0].used == 125.5


def test_parse_credits_rejects_a_payload_without_pools() -> None:
    """A total alone is not a balance: percentages need a pool to divide by."""
    assert codebuddy.parse_credits({"data": {"TotalCredits": "3511.97"}}) is None
    assert codebuddy.parse_credits({"msg": "OK"}) is None


def test_auth_header_accepts_cookie_token_and_bare_cookie_line(home: Path) -> None:
    write_auth(home, "Cookie: session=abc; uid=1")
    assert codebuddy._auth_header(home) == {"Cookie": "session=abc; uid=1"}
    write_auth(home, "Authorization: Bearer t0k")
    assert codebuddy._auth_header(home) == {"Authorization": "Bearer t0k"}
    write_auth(home, "session=abc; uid=1")
    assert codebuddy._auth_header(home) == {"Cookie": "session=abc; uid=1"}
    write_auth(home, "plain-token")
    assert codebuddy._auth_header(home) == {"Authorization": "Bearer plain-token"}
    write_auth(home, "X-Access-Token: abc123")
    assert codebuddy._auth_header(home) == {"X-Access-Token": "abc123"}


def test_balance_is_fetched_once_and_cached(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write_auth(home, "Cookie: session=abc")
    posts: list[dict] = []

    def fake_post(url: str, headers: dict, timeout: float) -> tuple[object, None, dict]:
        posts.append(headers)
        return SUMMARY, None, {}

    monkeypatch.setattr(codebuddy, "_post_summary", fake_post)
    first = codebuddy.latest_credits(home)
    second = codebuddy.latest_credits(home)
    assert first is not None and second is not None
    assert posts == [{"Cookie": "session=abc"}]
    assert codebuddy.cache_file(home).exists()


def test_no_auth_file_means_no_request(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        codebuddy, "_post_summary", lambda *a, **k: pytest.fail("must not call the API")
    )
    assert codebuddy.latest_credits(home) is None


def test_a_failed_refresh_keeps_the_last_good_balance(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_auth(home, "Cookie: session=abc")
    monkeypatch.setattr(
        codebuddy, "_post_summary", lambda url, headers, timeout: (SUMMARY, None, {})
    )
    good = codebuddy.latest_credits(home)
    assert good is not None

    later = good.captured_at + codebuddy.CREDITS_TTL + timedelta(minutes=1)
    monkeypatch.setattr(
        codebuddy,
        "_post_summary",
        lambda url, headers, timeout: (None, "HTTP 401, the cookie or token is not accepted", {}),
    )
    kept = codebuddy.latest_credits(home, now=later)
    assert kept is not None
    assert [p.total for p in kept.pools] == [500.0, 2775.0]


def test_status_shows_every_credit_pool(
    home: Path, monkeypatch: pytest.MonkeyPatch, wide_console: None
) -> None:
    write_transcript(home, [step("a", TODAY, usage={"input_tokens": 1, "output_tokens": 1})])
    write_auth(home, "Cookie: session=abc")
    monkeypatch.setattr(
        codebuddy, "_post_summary", lambda url, headers, timeout: (SUMMARY, None, {})
    )
    monkeypatch.setenv("PLANTRACK_HOME", str(home))

    row = next(s for s in collect_statuses(home) if s.plan_id == "codebuddy")
    assert [(q.kind, q.used, q.total) for q in row.quotas] == [
        ("credits:plan_base", 0.0, 500.0),
        ("credits:package", 0.0, 2775.0),
    ]
    assert row.subscription is not None
    assert row.subscription.plan_type == "体验版"
    assert row.note is None

    result = runner.invoke(app, ["status"])
    assert result.exit_code == 0
    assert "plan_base 0% used (0/500)" in result.output
    assert "package 0% used (0/2775)" in result.output


def test_a_rejected_cookie_is_named_in_the_note(
    home: Path, monkeypatch: pytest.MonkeyPatch, wide_console: None
) -> None:
    """A 401 must read as a bad cookie, not as an unexplained failure."""
    write_transcript(home, [step("a", TODAY, usage={"input_tokens": 1, "output_tokens": 1})])
    write_auth(home, "Cookie: session=...; other=...")
    monkeypatch.setattr(
        codebuddy,
        "_post_summary",
        lambda url, headers, timeout: (None, "HTTP 401, the cookie or token is not accepted", {}),
    )
    row = next(s for s in collect_statuses(home) if s.plan_id == "codebuddy")
    assert row.quotas == []
    assert row.note is not None
    assert "credit fetch failed: HTTP 401" in row.note
    assert "not accepted" in row.note


def test_endpoint_can_be_overridden_in_the_auth_file(home: Path) -> None:
    write_auth(home, "Cookie: session=abc")
    assert codebuddy.endpoint(home) == codebuddy.CREDITS_URL
    write_auth(
        home,
        "Cookie: session=abc\n"
        "URL: https://www.workbuddy.cn/billing/meter/get-user-resource-summary",
    )
    assert codebuddy.endpoint(home).startswith("https://www.workbuddy.cn/")


def test_pool_accepts_capacity_names_without_the_cycle_prefix() -> None:
    payload = {
        "data": {
            "Packages": [{"PackageName": "free", "TotalCapacity": "100", "UsedCapacity": "25"}]
        }
    }
    balance = codebuddy.parse_credits(payload)
    assert balance is not None
    assert (balance.pools[0].label, balance.pools[0].used, balance.pools[0].total) == (
        "free",
        25.0,
        100.0,
    )


def test_renewed_cookies_are_written_back(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The console renews its session per call; dropping it breaks the next one."""
    write_auth(home, "Cookie: session=old; session_2=keep; i18next=zh-CN")
    monkeypatch.setattr(
        codebuddy,
        "_post_summary",
        lambda url, headers, timeout: (
            SUMMARY,
            None,
            {"session": "new", "session_2": ""},
        ),
    )
    assert codebuddy.latest_credits(home) is not None
    saved = (home / ".codebuddy" / "plan-credits-auth").read_text(encoding="utf-8")
    assert "session=new" in saved
    assert "session_2=keep" in saved  # an empty renewal must not wipe it
    assert "i18next=zh-CN" in saved


def test_a_non_cookie_header_is_left_alone(home: Path) -> None:
    write_auth(home, "Authorization: Bearer t0k")
    assert codebuddy._save_cookies(home, {"session": "new"}) is False
    assert "Bearer t0k" in (home / ".codebuddy" / "plan-credits-auth").read_text(encoding="utf-8")


ACCOUNTS = {
    "code": 0,
    "msg": "OK",
    "data": {
        "Accounts": [
            {
                "PackageName": "CodeBuddy个人版拉新权益包",
                "PackageCode": "TCACA_code_030_BjS",
                "CapacityUnit": "credits",
                "CycleCapacitySize": 1500,
                "CycleCapacityUsed": 1384,
                "CycleCapacityRemain": 115,
                "CycleCapacitySizePrecise": "1500",
                "CycleCapacityUsedPrecise": "1384.91999968",
                "CycleEndTime": "2026-11-11 12:16:0",
            }
        ]
    },
}


def test_parse_credits_reads_the_free_package_accounts() -> None:
    balance = codebuddy.parse_credits(ACCOUNTS)
    assert balance is not None
    pool = balance.pools[0]
    assert (pool.label, pool.used, pool.total) == ("CodeBuddy个人版拉新权益包", 1384.0, 1500.0)
    assert pool.resets_at is not None
    assert pool.resets_at.utcoffset() == timedelta(hours=8)


def test_request_body_matches_the_console() -> None:
    body = codebuddy._request_body(codebuddy.CREDITS_URL)
    assert body == {}  # the WorkBuddy summary takes no body
    listed = codebuddy._request_body(
        "https://www.codebuddy.cn/billing/meter/get-user-resource-free-packages"
    )
    assert listed["PackageCodes"]
    assert listed["SlicePeriodStartTime"].endswith("00:00:00")
    assert listed["Status"] == [0]
