"""CodeBuddy Code (Tencent) local transcript usage.

CodeBuddy Code writes one JSONL transcript per session under
`~/.codebuddy/projects/<project>/<session>.jsonl`. Every model step carries a
`usage` block plus the model that answered it, so `usage --plan codebuddy` can
report tokens the same way the Claude transcripts do.

The CLI itself never reports a balance - no usage/credits/cost subcommand, no
billing request, and neither the login state nor the transcripts hold a plan
tier - so the credit figure is opt-in: it comes from the account's own billing
endpoint, using a credential the user puts in `~/.codebuddy/plan-credits-auth`
(one header line, either `Cookie: ...` or `Authorization: Bearer ...`).
Without that file the plan is usage-only, and the Note column says so.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import requests

from .. import fileutil, paths, payload_dump
from ..models import CREDITS_PREFIX, QuotaWindow, UsageRecord
from ..parsing import ms_to_datetime, parse_iso, positive_int, read_json_dict

PLAN_ID = "codebuddy"
SOURCE = "codebuddy"

CREDITS_URL = "https://www.codebuddy.cn/billing/meter/get-user-resource-summary"
AUTH_FILENAME = "plan-credits-auth"
# A billing round trip on every redraw would be rude; the balance moves far
# slower than that.
CREDITS_TTL = timedelta(minutes=10)
# Names the billing summary uses for the cycle's allowance. Only these exact
# keys are trusted: summing every number in the payload, as the abandoned
# shell script did, turns prices and counts into a fake balance.
_TOTAL_KEYS = ("cycleTotal", "cycleTotalQuota", "totalQuota")
_REMAIN_KEYS = ("cycleRemain", "cycleRemainQuota", "remainQuota")
_USED_KEYS = ("cycleUsed", "usedQuota")

# Only these records carry a model step; file-history, turn metrics and
# session metadata do not, and parsing them would just cost time.
_USAGE_TYPES = frozenset({"function_call", "message"})


def projects_dir(home: Path) -> Path:
    return paths.codebuddy_dir(home) / "projects"


def iter_usage(home: Path | None = None, since: date | None = None) -> Iterator[UsageRecord]:
    """Yield one record per model step recorded in the CodeBuddy transcripts."""
    home = home or paths.default_home()
    directory = projects_dir(home)
    if not directory.is_dir():
        return
    seen: set[str] = set()
    for file in sorted(directory.rglob("*.jsonl")):
        yield from _parse_transcript(file, since, seen)


def _parse_transcript(file: Path, since: date | None, seen: set[str]) -> Iterator[UsageRecord]:
    # Streamed: a long session's transcript can run to megabytes.
    try:
        with file.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if not line.strip():
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(entry, dict) or entry.get("type") not in _USAGE_TYPES:
                    continue
                message = entry.get("message")
                usage = message.get("usage") if isinstance(message, dict) else None
                if not isinstance(usage, dict):
                    continue
                record_id = entry.get("id")
                if isinstance(record_id, str):
                    if record_id in seen:
                        continue
                    seen.add(record_id)
                timestamp = ms_to_datetime(entry.get("timestamp"))
                if since is not None and timestamp is not None and timestamp.date() < since:
                    continue
                provider = entry.get("providerData")
                provider = provider if isinstance(provider, dict) else {}
                model = provider.get("model") or provider.get("requestModelName")
                if not isinstance(model, str) or not model:
                    model = "unknown"
                yield UsageRecord(
                    date=timestamp.date() if timestamp else date.min,
                    source=SOURCE,
                    plan_id=PLAN_ID,
                    model=model,
                    input_tokens=positive_int(usage.get("input_tokens")),
                    output_tokens=positive_int(usage.get("output_tokens")),
                    cache_read_tokens=positive_int(usage.get("cache_read_input_tokens")),
                    requests=1,
                )
    except OSError:
        return


@dataclass(frozen=True)
class CreditBalance:
    """The cycle allowance behind the account's credit figure."""

    captured_at: datetime
    used: float
    total: float

    @property
    def remaining(self) -> float:
        return max(0.0, self.total - self.used)


def auth_file(home: Path) -> Path:
    return paths.codebuddy_dir(home) / AUTH_FILENAME


def cache_file(home: Path) -> Path:
    return paths.ptk_data_dir(home) / "codebuddy-credits.json"


def _auth_header(home: Path) -> dict[str, str] | None:
    """The one header line from the opt-in auth file, shaped for requests.

    Accepted forms, in the order they are tried: one `Name: value` header line
    (Cookie, Authorization, or whatever name the console itself uses), a bare
    `a=b; c=d` cookie string, or a bare token (sent as a bearer). Anything else
    is treated as unusable rather than sent somewhere it would fail silently.
    """
    try:
        with auth_file(home).open("r", encoding="utf-8") as fh:
            line = fh.readline().strip()
    except OSError:
        return None
    if not line:
        return None
    name, sep, value = line.partition(":")
    header_name = name.strip()
    # Any single `Name: value` line goes through as that header, so a token the
    # console sends under a name of its own (not just Authorization) works
    # without a code change. A header name cannot contain a space.
    if sep and value.strip() and header_name and " " not in header_name:
        return {header_name: value.strip()}
    first = line.split("=", 1)[0]
    if "=" in line and " " not in first:
        return {"Cookie": line}
    return {"Authorization": f"Bearer {line}"}


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value < 0:
        return None
    return float(value)


def _find_number(payload: object, keys: tuple[str, ...]) -> float | None:
    """The first usable number stored under one of `keys`, at any depth."""
    if isinstance(payload, dict):
        for key in keys:
            found = _number(payload.get(key))
            if found is not None:
                return found
        for value in payload.values():
            found = _find_number(value, keys)
            if found is not None:
                return found
    elif isinstance(payload, list):
        for value in payload:
            found = _find_number(value, keys)
            if found is not None:
                return found
    return None


def parse_credits(payload: object, now: datetime | None = None) -> CreditBalance | None:
    """Read the cycle's used/total from a billing summary response.

    Only the documented allowance keys are read, at any depth (the response
    wraps them differently by account type). A payload without them is not a
    balance, and is reported as unreadable instead of guessed at.
    """
    total = _find_number(payload, _TOTAL_KEYS)
    remaining = _find_number(payload, _REMAIN_KEYS)
    used = _find_number(payload, _USED_KEYS)
    if used is None and total is not None and remaining is not None:
        used = max(0.0, total - remaining)
    if total is None and used is not None and remaining is not None:
        total = used + remaining
    if total is None or used is None or total <= 0:
        return None
    return CreditBalance(
        captured_at=now or datetime.now(tz=timezone.utc), used=min(used, total), total=total
    )


def _post_summary(headers: dict[str, str], timeout: float) -> tuple[object | None, str | None]:
    """POST the billing summary; returns (payload, why it failed).

    The reason matters to the user: a 401 means the stored cookie went stale,
    while a timeout or an HTML error page means something else entirely, and
    the Note column has room to say which.
    """
    try:
        response = requests.post(
            CREDITS_URL,
            headers={"Accept": "application/json", "Content-Type": "application/json", **headers},
            json={},
            timeout=timeout,
        )
    except requests.RequestException as exc:
        return None, type(exc).__name__
    if response.status_code == 401 or response.status_code == 403:
        return None, f"HTTP {response.status_code}, the cookie or token is not accepted"
    if response.status_code >= 400:
        return None, f"HTTP {response.status_code}"
    try:
        return response.json(), None
    except ValueError:
        return None, "response was not JSON"


def _load_cached(home: Path) -> CreditBalance | None:
    data = read_json_dict(cache_file(home))
    if not data:
        return None
    captured_at = parse_iso(data.get("captured_at"))
    used = _number(data.get("used"))
    total = _number(data.get("total"))
    if captured_at is None or used is None or total is None or total <= 0:
        return None
    return CreditBalance(captured_at=captured_at, used=used, total=total)


def _store_cached(home: Path, balance: CreditBalance) -> None:
    content = json.dumps(
        {
            "captured_at": balance.captured_at.isoformat(),
            "used": balance.used,
            "total": balance.total,
        }
    )
    fileutil.secure_write_text(cache_file(home), content)


def _store_error(home: Path, reason: str) -> None:
    """Keep the reason a refresh produced nothing, next to the old balance."""
    data = read_json_dict(cache_file(home)) or {}
    data["last_error"] = reason
    fileutil.secure_write_text(cache_file(home), json.dumps(data))


def last_error(home: Path) -> str | None:
    data = read_json_dict(cache_file(home))
    reason = data.get("last_error") if data else None
    return reason if isinstance(reason, str) else None


def latest_credits(
    home: Path, *, now: datetime | None = None, timeout: float = 8.0
) -> CreditBalance | None:
    """The newest balance, asking the billing API when the cache has aged out.

    A failed or unreadable refresh returns the last good balance rather than
    nothing: the Note column shows how old it is, which is more useful than a
    row that forgets what it knew a minute ago.
    """
    now = now or datetime.now(tz=timezone.utc)
    cached = _load_cached(home)
    headers = _auth_header(home)
    if headers is None or (cached is not None and now - cached.captured_at < CREDITS_TTL):
        return cached
    payload, reason = _post_summary(headers, timeout)
    if payload is not None:
        payload_dump.dump("codebuddy-credits", payload, home)
        balance = parse_credits(payload, now)
        if balance is not None:
            _store_cached(home, balance)
            return balance
        reason = "no credit allowance in the response"
    _store_error(home, reason or "unknown failure")
    return cached


def quota_window(balance: CreditBalance) -> QuotaWindow:
    remaining_percent = min(100.0, max(0.0, balance.remaining / balance.total * 100.0))
    return QuotaWindow(
        kind=f"{CREDITS_PREFIX}plan",
        remaining_percent=remaining_percent,
        resets_at=None,
        used=balance.used,
        total=balance.total,
    )


def credits_note(home: Path, balance: CreditBalance | None) -> str | None:
    """Explain a missing credit figure, or say nothing when one is shown."""
    if balance is not None:
        return None
    if _auth_header(home) is None:
        return f"usage only; add {AUTH_FILENAME} in ~/.codebuddy for a credit balance"
    reason = last_error(home)
    if reason is None:
        return "usage only; no credit balance fetched yet"
    return f"usage only; credit fetch failed: {reason}"
