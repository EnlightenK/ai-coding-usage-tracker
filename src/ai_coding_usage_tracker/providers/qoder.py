"""Qoder CLI (Intl and CN) credit balances, read from the CLI's own run logs.

The Qoder CLI shows its credit balance under `/usage`, fetched from
`GET {openapi}/api/v2/quota/usage` with the account's bearer token. That
token lives in an encrypted credential file plantrack deliberately does not
touch. Instead, qodercli up to 1.1.82 writes every quota response into its
per-run log as

    <iso-timestamp> INFO  debug.message [qoderApi] GET <url>/api/v2/quota/usage response: {...}

so the newest such line is a credential-free "last known balance", in the
same spirit as the Claude statusline capture. qodercli 1.1.83 stopped logging
the body, so on that version the snapshot no longer refreshes; the status row
says so instead of passing an old balance off as current.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .. import fileutil, paths
from ..models import CREDITS_PREFIX, QuotaWindow, SubscriptionInfo
from ..parsing import ms_to_datetime, parse_iso, read_json_dict

PLAN_DIRS: dict[str, str] = {"qoder-intl": ".qoder", "qoder-cn": ".qoder-cn"}
PLAN_IDS: tuple[str, ...] = tuple(PLAN_DIRS)
# Where each product installs its CLI binary (holds version.txt).
_BIN_DIRS: dict[str, str] = {"qoder-intl": "qodercli", "qoder-cn": "qoderclicn"}

SOURCE = "qodercli log"
QUOTA_MARKER = b"/api/v2/quota/usage response: "
# The last qodercli release known to log quota response bodies.
LAST_LOGGING_VERSION = (1, 1, 82)
# A snapshot older than this gets a staleness hint in the Note column.
STALE_AFTER = timedelta(hours=6)

# qodercli marks a never-expiring plan with a year-9999 epoch; it treats
# anything from year 3000 on as "no end date", and so do we.
NO_EXPIRY_MS = 32_503_651_200_000

_CHUNK = 1 << 20
# Bounds that keep a status check cheap on a machine with gigabytes of logs:
# a single run log can exceed 100 MB, and older runs cannot be newer anyway.
_MAX_RUN_FILES = 40
_MAX_TAIL_BYTES = 64 << 20
_MAX_LINE = 1 << 20


@dataclass(frozen=True)
class QoderSnapshot:
    """One logged quota response and when the CLI received it."""

    captured_at: datetime
    payload: dict


@dataclass
class QoderQuota:
    """Credit pools and plan state parsed from a quota/usage response."""

    active: bool | None
    quotas: list[QuotaWindow] = field(default_factory=list)
    subscription: SubscriptionInfo | None = None
    note: str | None = None


def qoder_dir(home: Path, plan_id: str) -> Path:
    return home / PLAN_DIRS[plan_id]


def status_file(home: Path, plan_id: str) -> Path:
    """The login state file Qoder keeps beside its data (no secrets in it)."""
    return qoder_dir(home, plan_id) / ".qoder-app-status.json"


def runs_dir(home: Path, plan_id: str) -> Path:
    return qoder_dir(home, plan_id) / "logs" / "runs"


def installed_version(home: Path, plan_id: str) -> tuple[int, ...] | None:
    """The installed CLI version from its version.txt, e.g. (1, 1, 83)."""
    path = qoder_dir(home, plan_id) / "bin" / _BIN_DIRS[plan_id] / "version.txt"
    try:
        return _parse_version(path.read_text(encoding="utf-8"))
    except OSError:
        return None


def _marker_lines(path: Path, marker: bytes) -> Iterator[bytes]:
    """Yield the lines of `path` containing `marker`, last line first.

    Only the final `_MAX_TAIL_BYTES` are examined, in `_CHUNK` steps, so a
    huge run log costs at most a bounded read rather than a full scan.
    """
    try:
        with path.open("rb") as fh:
            fh.seek(0, 2)
            pos = fh.tell()
            stop = max(0, pos - _MAX_TAIL_BYTES)
            carry = b""
            while pos > stop:
                size = min(_CHUNK, pos - stop)
                pos -= size
                fh.seek(pos)
                lines = (fh.read(size) + carry).split(b"\n")
                # The first piece may continue in the chunk before this one.
                carry = lines.pop(0) if pos > 0 else b""
                for line in reversed(lines):
                    if marker in line:
                        yield line
                if len(carry) > _MAX_LINE:
                    carry = b""
    except OSError:
        return


def _last_snapshot_in(path: Path) -> QoderSnapshot | None:
    """The newest parseable quota response in one run log."""
    for line in _marker_lines(path, QUOTA_MARKER):
        snapshot = parse_log_line(line)
        if snapshot is not None:
            return snapshot
    return None


def parse_log_line(line: bytes) -> QoderSnapshot | None:
    """Parse one logged quota response line into a timestamped payload."""
    index = line.find(QUOTA_MARKER)
    if index < 0:
        return None
    head = line[:index].split(b" ", 1)[0].decode("ascii", "replace")
    try:
        captured_at = datetime.fromisoformat(head)
    except ValueError:
        return None
    if captured_at.tzinfo is None:
        captured_at = captured_at.replace(tzinfo=timezone.utc)
    try:
        payload = json.loads(line[index + len(QUOTA_MARKER) :].decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    return QoderSnapshot(captured_at=captured_at, payload=payload)


def _parse_version(text: object) -> tuple[int, ...] | None:
    if not isinstance(text, str):
        return None
    try:
        return tuple(int(part) for part in text.strip().split("."))
    except ValueError:
        return None


def _run_version(run: Path) -> tuple[int, ...] | None:
    """The CLI version a run was made with, from its manifest.

    Only `cli_version` is read; the manifest also records the run's argv,
    which can hold prompts, and is never stored or shown.
    """
    manifest = read_json_dict(run / "manifest.json")
    return _parse_version(manifest.get("cli_version")) if manifest else None


def cache_file(home: Path, plan_id: str) -> Path:
    return paths.ptk_data_dir(home) / f"{plan_id}-credits.json"


def _sanitized(payload: dict) -> dict:
    """Keep only the fields the status row needs; ids and URLs are dropped."""
    pool_keys = ("total", "used", "remaining", "available")

    def pool(value: object) -> dict | None:
        if not isinstance(value, dict):
            return None
        return {key: value[key] for key in pool_keys if key in value}

    packages = payload.get("dedicatedResourcePackages")
    kept: dict = {
        "expiresAt": payload.get("expiresAt"),
        "isQuotaExceeded": payload.get("isQuotaExceeded"),
        "userQuota": pool(payload.get("userQuota")),
        "addOnQuota": pool(payload.get("addOnQuota")),
        "orgResourcePackage": pool(payload.get("orgResourcePackage")),
    }
    if isinstance(packages, list):
        kept["dedicatedResourcePackages"] = [p for p in map(pool, packages) if p is not None]
    return {key: value for key, value in kept.items() if value is not None}


def _load_cached(home: Path, plan_id: str) -> QoderSnapshot | None:
    data = read_json_dict(cache_file(home, plan_id))
    if not data or not isinstance(data.get("payload"), dict):
        return None
    captured_at = parse_iso(data.get("captured_at"))
    if captured_at is None:
        return None
    return QoderSnapshot(captured_at=captured_at, payload=data["payload"])


def _store_cached(home: Path, plan_id: str, snapshot: QoderSnapshot) -> None:
    content = json.dumps(
        {"captured_at": snapshot.captured_at.isoformat(), "payload": _sanitized(snapshot.payload)}
    )
    fileutil.secure_write_text(cache_file(home, plan_id), content)


def latest_snapshot(home: Path, plan_id: str) -> QoderSnapshot | None:
    """Return the newest known quota response for a Qoder plan.

    The last good snapshot is kept under ~/.local/ptk/, because run logs
    rotate and a busy machine writes dozens of runs a day: once the CLI stops
    logging bodies (1.1.83+), the run that held the last one soon falls out of
    any bounded scan. Each call then only visits logs written after that
    snapshot, newest first, skipping runs made by a CLI that logs no bodies.
    A log last written before the best snapshot so far cannot hold a newer
    one, which ends the search.
    """
    cached = _load_cached(home, plan_id)
    best = cached
    directory = runs_dir(home, plan_id)
    logs: list[tuple[float, Path]] = []
    if directory.is_dir():
        for path in directory.glob("*/qodercli.log"):
            try:
                logs.append((path.stat().st_mtime, path))
            except OSError:
                continue
    logs.sort(reverse=True)
    for mtime, path in logs[:_MAX_RUN_FILES]:
        if best is not None and mtime < best.captured_at.timestamp():
            break
        version = _run_version(path.parent)
        if version is not None and version > LAST_LOGGING_VERSION:
            continue
        snapshot = _last_snapshot_in(path)
        if snapshot is not None and (best is None or snapshot.captured_at > best.captured_at):
            best = snapshot
    if best is not None and best is not cached:
        _store_cached(home, plan_id, best)
    return best


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _pool_window(label: str, pool: object, *, org: bool = False) -> QuotaWindow | None:
    """Turn one credit pool into a window; empty (0-credit) pools are skipped.

    qodercli renders an org pool's size as used + remaining rather than its
    `total`, so the same is done here.
    """
    if not isinstance(pool, dict):
        return None
    used = _number(pool.get("used"))
    if org:
        remaining = _number(pool.get("remaining"))
        total = used + remaining if used is not None and remaining is not None else None
    else:
        total = _number(pool.get("total"))
    if used is None or total is None or total <= 0:
        return None
    remaining_percent = min(100.0, max(0.0, 100.0 - used / total * 100.0))
    return QuotaWindow(
        kind=f"{CREDITS_PREFIX}{label}",
        remaining_percent=remaining_percent,
        resets_at=None,
        used=used,
        total=total,
    )


def parse_quota_usage(payload: dict, now: datetime | None = None) -> QoderQuota:
    """Parse a /api/v2/quota/usage response into credit windows."""
    now = now or datetime.now(tz=timezone.utc)
    quotas: list[QuotaWindow] = []
    plan_pool = payload.get("userQuota")
    for label, pool, org in (
        ("plan", plan_pool, False),
        ("add-on", payload.get("addOnQuota"), False),
        ("org", payload.get("orgResourcePackage"), True),
    ):
        window = _pool_window(label, pool, org=org)
        if window is not None:
            quotas.append(window)
    packages = payload.get("dedicatedResourcePackages")
    for package in packages if isinstance(packages, list) else []:
        if not isinstance(package, dict) or package.get("available") is False:
            continue
        window = _pool_window("package", package)
        if window is not None:
            quotas.append(window)

    plan_total = _number(plan_pool.get("total")) if isinstance(plan_pool, dict) else None
    # Free accounts carry an empty plan pool; a paid tier's name is not in
    # this response, so it is left unset rather than guessed.
    plan_type = "free" if not plan_total else None
    expires_ms = payload.get("expiresAt")
    valid_until = None
    if isinstance(expires_ms, (int, float)) and 0 < expires_ms < NO_EXPIRY_MS:
        valid_until = ms_to_datetime(expires_ms)
    days_left = (valid_until - now).total_seconds() / 86400 if valid_until else None
    subscription = SubscriptionInfo(
        plan_type=plan_type, valid_until=valid_until, days_left=days_left, source=SOURCE
    )

    exceeded = payload.get("isQuotaExceeded") is True
    note = "credits exhausted" if exceeded else None
    if not quotas and note is None:
        note = "no credit pools in the logged quota response"
    return QoderQuota(
        active=False if exceeded else True,
        quotas=quotas,
        subscription=subscription,
        note=note,
    )


def _no_longer_logs(home: Path, plan_id: str) -> str | None:
    """The installed CLI version, when it is one that logs no quota bodies."""
    version = installed_version(home, plan_id)
    if version is None or version <= LAST_LOGGING_VERSION:
        return None
    return ".".join(str(part) for part in version)


def stale_note(home: Path, plan_id: str, captured_at: datetime) -> str | None:
    """Explain a snapshot that cannot, or did not lately, refresh."""
    version = _no_longer_logs(home, plan_id)
    if version is not None:
        return f"qodercli {version} no longer logs credits; balance frozen at this snapshot"
    if datetime.now(tz=timezone.utc) - captured_at >= STALE_AFTER:
        return "run /usage in qodercli to refresh"
    return None


def missing_note(home: Path, plan_id: str) -> str:
    """Explain why no snapshot exists at all."""
    version = _no_longer_logs(home, plan_id)
    if version is not None:
        return (
            f"no credit snapshot found, and qodercli {version} no longer logs credits "
            "(1.1.82 and earlier do)"
        )
    return "no credit snapshot in the qodercli logs yet; run /usage in qodercli"
