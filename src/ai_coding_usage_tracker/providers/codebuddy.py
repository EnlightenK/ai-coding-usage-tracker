"""CodeBuddy Code (Tencent) local transcript usage.

CodeBuddy Code writes one JSONL transcript per session under
`~/.codebuddy/projects/<project>/<session>.jsonl`. Every model step carries a
`usage` block plus the model that answered it, so `usage --plan codebuddy` can
report tokens the same way the Claude transcripts do.

The CLI itself never reports a balance - no usage/credits/cost subcommand, no
billing request, and neither the login state nor the transcripts hold a plan
tier - so the credit figure is opt-in: it comes from the WorkBuddy console's
billing summary, using the cookie the user puts in
`~/.codebuddy/plan-credits-auth`. Without that file the plan is usage-only,
and the Note column says so.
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

CREDITS_URL = "https://www.workbuddy.cn/billing/meter/get-user-resource-summary"
# Catalog codes the console asks for. Anything outside this list the account
# does not have, so sending all of them is the same as sending none.
_PACKAGE_CODES = (
    "TCACA_code_008_cfWoLwvjU4",
    "TCACA_code_007_nzdH5h4Nl0",
    "TCACA_code_028_NtpWi0jzXs",
    "TCACA_code_029_6wCGEWquYy",
    "TCACA_code_030_BjSt89qTvr",
)
AUTH_FILENAME = "plan-credits-auth"
# A billing round trip on every redraw would be rude; the balance moves far
# slower than that.
CREDITS_TTL = timedelta(minutes=10)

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
class CreditPool:
    """One credit pool in the billing summary (a plan group or a package)."""

    label: str
    used: float
    total: float
    resets_at: datetime | None = None


@dataclass(frozen=True)
class CreditBalance:
    """The cycle allowance the WorkBuddy billing summary reports."""

    captured_at: datetime
    pools: list[CreditPool]
    plan_name: str | None = None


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


def _wallclock(value: object) -> datetime | None:
    """A `2026-11-11 12:16:0` stamp, in the account's UTC+8 wall clock."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.strptime(value.strip(), "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    return parsed.replace(tzinfo=timezone(timedelta(hours=8)))


def _amount(value: object) -> float | None:
    """A capacity, which this API serialises as a decimal string."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        try:
            number = float(value.strip())
        except ValueError:
            return None
    else:
        return None
    return None if number < 0 else number


def endpoint(home: Path) -> str:
    """The billing URL: the default host, or a `URL: ...` line in the auth file.

    CodeBuddy and WorkBuddy expose the same summary under different hosts, and
    an account may live on either, so the choice belongs to the user.
    """
    try:
        lines = auth_file(home).read_text(encoding="utf-8").splitlines()
    except OSError:
        return CREDITS_URL
    for line in lines[1:]:
        name, sep, value = line.partition(":")
        if sep and name.strip().lower() == "url" and value.strip().startswith("https://"):
            return value.strip()
    return CREDITS_URL


_TOTAL_FIELDS = (
    "CycleTotalCapacity",
    "CycleCapacitySize",
    "CycleCapacitySizePrecise",
    "TotalCapacity",
)
_USED_FIELDS = (
    "CycleUsedCapacity",
    "CycleCapacityUsed",
    "CycleCapacityUsedPrecise",
    "UsedCapacity",
)


def _first_amount(entry: dict, fields: tuple[str, ...]) -> float | None:
    """The first field carrying a number - zero is a value, not a miss."""
    for field in fields:
        value = _amount(entry.get(field))
        if value is not None:
            return value
    return None


def _pool(label: str, entry: object) -> CreditPool | None:
    """One pool entry, if it has a positive total and a usable used count.

    `CycleTotalCapacity` is what WorkBuddy's summary calls it; the free-package
    listing spells the same three numbers without the `Cycle` prefix.
    """
    if not isinstance(entry, dict):
        return None
    # WorkBuddy: CycleTotalCapacity/CycleUsedCapacity. CodeBuddy's
    # free-packages: CycleCapacitySize/CycleCapacityUsed, with a `Precise`
    # decimal-string twin that survives rounding.
    total = _first_amount(entry, _TOTAL_FIELDS)
    used = _first_amount(entry, _USED_FIELDS)
    if total is None or used is None or total <= 0:
        return None
    return CreditPool(
        label=label,
        used=min(used, total),
        total=total,
        resets_at=_wallclock(entry.get("CycleEndTime")),
    )


def parse_credits(payload: object, now: datetime | None = None) -> CreditBalance | None:
    """Read the cycle's pools from a `get-user-resource-summary` response.

    `data.CreditGroups` holds the plan's own pools (e.g. `plan_base`) and
    `data.Packages` the add-on packages; both carry capacities as strings. A
    payload without a single usable pool is not a balance, and is reported as
    unreadable instead of guessed at.
    """
    if not isinstance(payload, dict):
        return None
    data = payload.get("data")
    if not isinstance(data, dict):
        return None
    pools: list[CreditPool] = []
    for group in data.get("CreditGroups") or []:
        kind = group.get("Kind") if isinstance(group, dict) else None
        pool = _pool(kind if isinstance(kind, str) and kind else "plan", group)
        if pool is not None:
            pools.append(pool)
    for account in data.get("Accounts") or []:
        if not isinstance(account, dict):
            continue
        label = account.get("PackageName") or account.get("PackageCode") or "package"
        pool = _pool(label if isinstance(label, str) and label else "package", account)
        if pool is not None:
            pools.append(pool)
    for package in data.get("Packages") or []:
        label = package.get("PackageName") or "package" if isinstance(package, dict) else "package"
        pool = _pool(label if isinstance(label, str) and label else "package", package)
        if pool is not None:
            pools.append(pool)
    if not pools:
        return None
    name = data.get("SubscriptionPackageName")
    return CreditBalance(
        captured_at=now or datetime.now(tz=timezone.utc),
        pools=pools,
        plan_name=name if isinstance(name, str) and name else None,
    )


def _request_body(url: str) -> dict:
    """The body the console sends: filters for the package listing, nothing else."""
    if "free-packages" not in url:
        return {}
    today = datetime.now(tz=timezone(timedelta(hours=8))).date().isoformat()
    return {
        "PageNumber": 1,
        "PageSize": 200,
        "Status": [0],
        "SlicePeriodStartTime": f"{today} 00:00:00",
        "SlicePeriodEndTime": f"{today} 23:59:59",
        "PackageCodes": list(_PACKAGE_CODES),
    }


def _post_summary(
    url: str, headers: dict[str, str], timeout: float
) -> tuple[object | None, str | None, dict[str, str]]:
    """POST the billing summary; returns (payload, why it failed).

    The reason matters to the user: a 401 means the stored cookie went stale,
    while a timeout or an HTML error page means something else entirely, and
    the Note column has room to say which. The third element is every cookie
    the response (re)issued - the console's session is renewed per call, so
    dropping them is what makes the next call fail.
    """
    try:
        response = requests.post(
            url,
            headers={
                # The console sends these, and the gateway is stricter without
                # them: the same cookie gets 401 when they are missing.
                "Accept": "application/json, text/plain, */*",
                "Content-Type": "application/json",
                "Origin": "https://www.codebuddy.cn",
                "Referer": "https://www.codebuddy.cn/profile/billing",
                "x-client-platform": "web",
                **headers,
            },
            json=_request_body(url),
            timeout=timeout,
        )
    except requests.RequestException as exc:
        return None, type(exc).__name__, {}
    renewed = {name: value for name, value in response.cookies.items() if value}
    if response.status_code in {401, 403}:
        reason = f"HTTP {response.status_code}, the cookie or token is not accepted"
        return None, reason, renewed
    if response.status_code >= 400:
        return None, f"HTTP {response.status_code}", renewed
    try:
        return response.json(), None, renewed
    except ValueError:
        return None, "response was not JSON", renewed


def _load_cached(home: Path) -> CreditBalance | None:
    data = read_json_dict(cache_file(home))
    if not data:
        return None
    captured_at = parse_iso(data.get("captured_at"))
    if captured_at is None:
        return None
    pools: list[CreditPool] = []
    for entry in data.get("pools") or []:
        if not isinstance(entry, dict):
            continue
        label = entry.get("label")
        used = _amount(entry.get("used"))
        total = _amount(entry.get("total"))
        if isinstance(label, str) and used is not None and total is not None and total > 0:
            pools.append(CreditPool(label=label, used=used, total=total))
    if not pools:
        return None
    name = data.get("plan_name")
    return CreditBalance(
        captured_at=captured_at,
        pools=pools,
        plan_name=name if isinstance(name, str) and name else None,
    )


def _store_cached(home: Path, balance: CreditBalance) -> None:
    content = json.dumps(
        {
            "captured_at": balance.captured_at.isoformat(),
            "plan_name": balance.plan_name,
            "pools": [
                {"label": pool.label, "used": pool.used, "total": pool.total}
                for pool in balance.pools
            ],
        }
    )
    fileutil.secure_write_text(cache_file(home), content)


def _save_cookies(home: Path, cookies: dict[str, str]) -> bool:
    """Write renewed cookies back into the auth file's Cookie line.

    The console's session is renewed on every response and the previous value
    stops working, so a static copy is good for one call. Keeping the renewed
    values is what lets a single paste keep working; the price is that the
    browser tab holding the old value is signed out. Only a `Cookie:` header is
    rewritten - an Authorization token has nothing to renew.
    """
    try:
        lines = auth_file(home).read_text(encoding="utf-8").splitlines()
    except OSError:
        return False
    if not lines:
        return False
    name, sep, value = lines[0].partition(":")
    if not sep or name.strip().lower() != "cookie" or not value.strip():
        return False
    pairs = [p.strip() for p in value.split(";") if "=" in p]
    order = [p.split("=", 1)[0] for p in pairs]
    jar = {p.split("=", 1)[0]: p.split("=", 1)[1] for p in pairs}
    changed = False
    for cookie_name, cookie_value in cookies.items():
        # A cleared cookie (empty value) is what the gateway sends on a 401; it
        # must not wipe a value that still works.
        if not cookie_value:
            continue
        if cookie_name not in jar:
            order.append(cookie_name)
        if jar.get(cookie_name) != cookie_value:
            jar[cookie_name] = cookie_value
            changed = True
    if not changed:
        return False
    merged = "; ".join(f"{key}={jar[key]}" for key in order if key in jar)
    lines[0] = f"{name.strip()}: {merged}"
    return fileutil.secure_write_text(auth_file(home), "\n".join(lines) + "\n")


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
    payload, reason, renewed = _post_summary(endpoint(home), headers, timeout)
    if renewed:
        _save_cookies(home, renewed)
    if payload is not None:
        payload_dump.dump("codebuddy-credits", payload, home)
        balance = parse_credits(payload, now)
        if balance is not None:
            _store_cached(home, balance)
            return balance
        reason = "no credit pools in the response"
    _store_error(home, reason or "unknown failure")
    return cached


def quota_windows(balance: CreditBalance) -> list[QuotaWindow]:
    """One credit window per pool the summary reported."""
    windows: list[QuotaWindow] = []
    for pool in balance.pools:
        remaining_percent = min(100.0, max(0.0, (pool.total - pool.used) / pool.total * 100.0))
        windows.append(
            QuotaWindow(
                kind=f"{CREDITS_PREFIX}{pool.label}",
                remaining_percent=remaining_percent,
                resets_at=pool.resets_at,
                used=pool.used,
                total=pool.total,
            )
        )
    return windows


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
