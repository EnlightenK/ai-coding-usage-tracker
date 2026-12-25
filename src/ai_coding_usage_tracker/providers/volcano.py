"""Volcano Engine Ark subscription quotas, read through the ArkCLI.

ArkCLI (`arkcli`) owns the user's Volcano Engine login and exposes the
account's Agent Plan / Coding Plan subscriptions through two read-only
commands:

* `arkcli usage plan --format json` - the live quota snapshot per subscribed
  product (5h / weekly / monthly windows, used and total AFP, reset times).
* `arkcli plans get --format json` - the subscriptions themselves, with their
  status and expiry date.

plantrack shells out to the CLI the same way the Antigravity provider shells
out to `agy usage`, and never reads ArkCLI's credentials itself.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .. import paths
from ..models import QuotaWindow, SubscriptionInfo
from ..parsing import parse_iso

PLAN_ID = "volcano"
SOURCE = "arkcli"
EXECUTABLE_ENV = "PLANTRACK_ARKCLI_EXECUTABLE"
DEFAULT_TIMEOUT = 25.0

# Profile types in ~/.arkcli/config.yaml that carry a subscription. A
# `platform` profile is pay-as-you-go and has no quota snapshot to track.
PLAN_PROFILE_TYPES: frozenset[str] = frozenset(
    {"agent-plan", "coding-plan", "agent-plan-team", "coding-plan-team"}
)

_PRODUCT_LABELS: dict[str, str] = {
    "agent-plan": "Agent Plan",
    "coding-plan": "Coding Plan",
    "agent-plan-team": "Agent Plan Team",
    "coding-plan-team": "Coding Plan Team",
    "agent-plan-team-shared-pool": "Agent Plan Shared Pool",
}
_PRODUCT_ORDER: tuple[str, ...] = (
    "agent-plan",
    "coding-plan",
    "agent-plan-team",
    "coding-plan-team",
    "agent-plan-team-shared-pool",
)
_RUNNING_STATUSES = frozenset({"running", "effective", "active"})

# Only the variables the CLI needs to find its config and runtime. The parent
# environment is never forwarded wholesale: arkcli should not observe
# plantrack's own secrets such as PLANTRACK_CLAUDE_SESSION_KEY.
_CHILD_ENV_KEYS = (
    "PATH",
    "HOME",
    "USERPROFILE",
    "SYSTEMROOT",
    "SYSTEMDRIVE",
    "COMSPEC",
    "TEMP",
    "TMP",
    "APPDATA",
    "LOCALAPPDATA",
    "TZ",
    "ARK_PROFILE",
)

_PROFILE_TYPE_RE = re.compile(r"^\s+type:\s*['\"]?([a-z0-9-]+)['\"]?\s*(?:#.*)?$")


@dataclass
class VolcanoStatus:
    """Quota and subscription state parsed from ArkCLI's JSON output."""

    active: bool | None
    quotas: list[QuotaWindow] = field(default_factory=list)
    subscription: SubscriptionInfo | None = None
    note: str | None = None


def config_file(home: Path) -> Path:
    """The ArkCLI config file; only profile types are ever read from it."""
    return paths.arkcli_dir(home) / "config.yaml"


def has_plan_profile(home: Path) -> bool:
    """Whether ArkCLI has a configured Agent Plan / Coding Plan profile.

    Only the profile type is inspected; tokens and API keys live in other
    files under ~/.arkcli and are never read by plantrack.
    """
    try:
        text = config_file(home).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    for line in text.splitlines():
        match = _PROFILE_TYPE_RE.match(line)
        if match and match.group(1) in PLAN_PROFILE_TYPES:
            return True
    return False


def find_executable(home: Path | None = None) -> str | None:
    """Locate ArkCLI: env override, then PATH, then the usual install spots."""
    home = home or paths.default_home()
    candidates: list[str] = []
    configured = os.environ.get(EXECUTABLE_ENV)
    if configured:
        candidates.append(configured)
    on_path = shutil.which("arkcli")
    if on_path:
        candidates.append(on_path)
    candidates.extend(
        [
            str(home / "AppData" / "Roaming" / "npm" / "arkcli.cmd"),
            str(home / "AppData" / "Roaming" / "npm" / "arkcli.exe"),
            str(home / ".local" / "bin" / "arkcli"),
        ]
    )
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return candidate
    return None


def _child_env() -> dict[str, str]:
    env = {key: os.environ[key] for key in _CHILD_ENV_KEYS if key in os.environ}
    env.update(
        {
            "ARKCLI_NO_UPDATE_NOTIFIER": "1",
            "ARKCLI_CALLER_TYPE": "ai_agent",
            "ARKCLI_CALLER_NAME": "plantrack",
            "ARKCLI_SKILL_NAME": "plantrack",
        }
    )
    return env


def _run(executable: str, args: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [executable, *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        env=_child_env(),
        check=False,
    )


def _safe_run(
    executable: str, args: list[str], timeout: float
) -> tuple[subprocess.CompletedProcess[str] | None, str | None]:
    try:
        return _run(executable, args, timeout), None
    except subprocess.TimeoutExpired:
        return None, f"timed out after {timeout:.0f}s"
    except OSError as exc:
        return None, str(exc)


def _run_commands(
    executable: str, timeout: float
) -> list[tuple[subprocess.CompletedProcess[str] | None, str | None]]:
    """Run the quota and subscription queries concurrently, one timeout total."""
    commands = (
        ["usage", "plan", "--format", "json"],
        ["plans", "get", "--format", "json"],
    )
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(_safe_run, executable, args, timeout) for args in commands]
        return [future.result() for future in futures]


def _failure_reason(completed: subprocess.CompletedProcess[str] | None, error: str | None) -> str:
    if error:
        return error
    lines = (completed.stderr or "").strip().splitlines() if completed else []
    if lines:
        return lines[-1]
    if completed is not None and completed.returncode:
        return f"exit code {completed.returncode}"
    return "unknown failure"


def fetch_status(
    home: Path | None = None, *, timeout: float = DEFAULT_TIMEOUT, now: datetime | None = None
) -> VolcanoStatus:
    """Ask ArkCLI for the account's subscription quota snapshot."""
    home = home or paths.default_home()
    executable = find_executable(home)
    if executable is None:
        return VolcanoStatus(
            active=None,
            note="arkcli not found (install ArkCLI or set " + EXECUTABLE_ENV + ")",
        )
    usage_result, plans_result = _run_commands(executable, timeout)
    usage_completed, usage_error = usage_result
    if usage_completed is None or usage_completed.returncode != 0:
        reason = _failure_reason(usage_completed, usage_error)
        return VolcanoStatus(active=None, note=f"arkcli usage plan failed: {reason}")

    plans_text: str | None = None
    plans_problem: str | None = None
    plans_completed, plans_error = plans_result
    if plans_completed is None or plans_completed.returncode != 0:
        reason = _failure_reason(plans_completed, plans_error)
        plans_problem = f"subscription state unavailable: {reason}"
    else:
        plans_text = plans_completed.stdout

    status = parse_status(usage_completed.stdout, plans_text, now=now)
    if plans_problem:
        status.note = "; ".join(part for part in (status.note, plans_problem) if part) or None
    return status


def parse_status(
    usage_text: str, plans_text: str | None = None, *, now: datetime | None = None
) -> VolcanoStatus:
    """Parse `usage plan` (and optionally `plans get`) JSON into status."""
    now = now or datetime.now(tz=timezone.utc)
    try:
        payload = json.loads(usage_text)
    except ValueError:
        return VolcanoStatus(active=None, note="arkcli usage plan returned invalid JSON")
    if not isinstance(payload, dict):
        return VolcanoStatus(active=None, note="arkcli usage plan returned an unexpected payload")
    items = payload.get("items")
    if not isinstance(items, list):
        return VolcanoStatus(active=None, note="arkcli usage plan returned no items")

    entries = [item for item in items if isinstance(item, dict)]
    errors = [
        f"{_text(item.get('product')) or 'unknown'}: {item['error']}"
        for item in entries
        if isinstance(item.get("error"), str) and item["error"]
    ]
    subscribed = [item for item in entries if item.get("subscribed") is True]
    if not subscribed:
        note = "no active Volcano Ark subscription"
        if errors:
            note = f"{note} ({'; '.join(errors)})"
        return VolcanoStatus(active=False, note=note)

    primary = min(subscribed, key=_product_rank)
    product = _text(primary.get("product")) or "agent-plan"
    edition = _text(primary.get("edition"))
    tier = _text(primary.get("tier"))
    label = _PRODUCT_LABELS.get(product, product)
    plan_type = f"{label} {tier}" if tier else label

    quotas = _quota_windows(primary.get("periods"))

    notes: list[str] = []
    others = [item for item in subscribed if item is not primary]
    if others:
        notes.append("also active: " + ", ".join(_item_label(item) for item in others))
    if errors:
        notes.append("errors: " + "; ".join(errors))
    if primary.get("has_developer_reward") is True:
        notes.append("developer reward quota included")
    if not quotas:
        notes.append("subscription active but no quota periods returned")

    subscription = SubscriptionInfo(
        plan_type=plan_type, valid_until=None, days_left=None, source=SOURCE
    )
    active: bool | None = True

    if plans_text is not None:
        plans, problem = _parse_plans(plans_text)
        if problem is not None:
            notes.append(f"subscription state unavailable: {problem}")
        elif plans is not None:
            entry = _match_plan(plans, product, edition, tier)
            if entry is not None:
                subscription, plan_note, status_active = _apply_plan_entry(
                    subscription, entry, product, tier, now
                )
                if plan_note:
                    notes.append(plan_note)
                if status_active is not None:
                    active = status_active
    return VolcanoStatus(
        active=active,
        quotas=quotas,
        subscription=subscription,
        note="; ".join(notes) or None,
    )


def _parse_plans(text: str) -> tuple[list[dict] | None, str | None]:
    try:
        payload = json.loads(text)
    except ValueError:
        return None, "invalid JSON"
    if not isinstance(payload, dict) or not isinstance(payload.get("plans"), list):
        return None, "unexpected payload"
    return [entry for entry in payload["plans"] if isinstance(entry, dict)], None


def _match_plan(
    plans: list[dict], product: str, edition: str | None, tier: str | None
) -> dict | None:
    key = "agent-plan-team" if product == "agent-plan-team-shared-pool" else product
    candidates = [entry for entry in plans if _text(entry.get("key")) == key]
    if not candidates:
        return None

    def score(entry: dict) -> int:
        points = 0
        if edition and _text(entry.get("scope")) == edition:
            points += 2
        if tier and _text(entry.get("tier")) == tier:
            points += 1
        return points

    return max(candidates, key=score)


def _apply_plan_entry(
    subscription: SubscriptionInfo,
    entry: dict,
    product: str,
    tier: str | None,
    now: datetime,
) -> tuple[SubscriptionInfo, str | None, bool | None]:
    plan_type = subscription.plan_type
    entry_tier = _text(entry.get("tier"))
    if not tier and entry_tier:
        label = _PRODUCT_LABELS.get(product, product)
        plan_type = f"{label} {entry_tier}"
    valid_until = parse_iso(entry.get("expires_at"))
    days_left = (valid_until - now).total_seconds() / 86400 if valid_until else None
    status_text = _text(entry.get("status"))
    updated = SubscriptionInfo(
        plan_type=plan_type,
        valid_until=valid_until,
        days_left=days_left,
        status=status_text,
        source=SOURCE,
    )
    active: bool | None = None
    note: str | None = None
    if status_text and status_text.lower() not in _RUNNING_STATUSES:
        active = False
        note = f"subscription status: {status_text}"
    elif status_text:
        active = True
    return updated, note, active


def _quota_windows(periods: object) -> list[QuotaWindow]:
    if not isinstance(periods, list):
        return []
    windows: list[QuotaWindow] = []
    seen: set[str] = set()
    for period in periods:
        window = _period_window(period)
        if window is None or window.kind in seen:
            continue
        seen.add(window.kind)
        windows.append(window)
    return windows


def _period_window(period: object) -> QuotaWindow | None:
    if not isinstance(period, dict):
        return None
    kind = _text(period.get("label"))
    if kind is None:
        return None
    used = _number(period.get("used"))
    total = _number(period.get("total"))
    percent = _number(period.get("percent"))
    if percent is None and used is not None and total is not None and total > 0:
        percent = used / total * 100.0
    remaining = None
    if percent is not None:
        remaining = min(100.0, max(0.0, 100.0 - percent))
    return QuotaWindow(
        kind=kind,
        remaining_percent=remaining,
        resets_at=parse_iso(period.get("reset_at")),
        used=used,
        total=total,
    )


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _text(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped or None


def _product_rank(item: dict) -> int:
    product = _text(item.get("product")) or ""
    try:
        return _PRODUCT_ORDER.index(product)
    except ValueError:
        return len(_PRODUCT_ORDER)


def _item_label(item: dict) -> str:
    product = _text(item.get("product")) or "subscription"
    label = _PRODUCT_LABELS.get(product, product)
    tier = _text(item.get("tier"))
    return f"{label} {tier}" if tier else label
