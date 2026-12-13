"""Antigravity (Google) provider: quota from its CLI and token usage from its DBs.

Two very different channels are both owned by the `agy` CLI:

* quota comes from `agy usage --json`, the same command the CLI's /usage
  slash command renders. The language server's own quota endpoint answers
  PERMISSION_DENIED for consumer accounts, so the CLI is the only reliable
  route and plantrack shells out to it instead of talking to Google.
* token usage comes from the SQLite conversation stores under
  `~/.gemini/antigravity-cli/conversations/`. They hold protobuf blobs with no
  published schema, so the few fields plantrack needs are read from the wire
  format directly. Everything is parsed defensively: an unfamiliar layout
  yields no rows rather than a crash.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path

from .. import paths
from ..models import QuotaWindow, UsageRecord
from ..parsing import parse_iso

EXECUTABLE_ENV = "PLANTRACK_AGY_EXECUTABLE"
DEFAULT_TIMEOUT = 25.0

# Only the variables a child process genuinely needs. The parent environment is
# never forwarded wholesale: the `agy` binary should not observe plantrack's
# own secrets such as PLANTRACK_CLAUDE_SESSION_KEY.
_CHILD_ENV_KEYS = (
    "PATH",
    "HOME",
    "USERPROFILE",
    "SYSTEMROOT",
    "SYSTEMDRIVE",
    "TEMP",
    "TMP",
    "APPDATA",
    "LOCALAPPDATA",
    "TZ",
)

# Windows install location of the CLI, relative to the scanned home.
_WINDOWS_RELATIVE_EXE = ("AppData", "Local", "agy", "bin", "agy.exe")


@dataclass(frozen=True)
class QuotaSummary:
    """Quota answer from `agy usage`, shaped for PlanStatus."""

    active: bool | None
    quotas: list[QuotaWindow] = field(default_factory=list)
    note: str | None = None


def find_executable(home: Path | None = None) -> str | None:
    """Locate the Antigravity CLI: env override, then PATH, then the Windows install."""
    home = home or paths.default_home()
    candidates: list[str] = []
    configured = os.environ.get(EXECUTABLE_ENV)
    if configured:
        candidates.append(configured)
    on_path = shutil.which("agy")
    if on_path:
        candidates.append(on_path)
    candidates.append(str(home.joinpath(*_WINDOWS_RELATIVE_EXE)))
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return candidate
    return None


def _run(executable: str, timeout: float) -> subprocess.CompletedProcess[str]:
    env = {key: os.environ[key] for key in _CHILD_ENV_KEYS if key in os.environ}
    return subprocess.run(
        [executable, "usage", "--json"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        env=env,
        check=False,
    )


def fetch_quota(home: Path | None = None, *, timeout: float = DEFAULT_TIMEOUT) -> QuotaSummary:
    """Ask the CLI for the account's quota summary; failures become a note."""
    home = home or paths.default_home()
    executable = find_executable(home)
    if executable is None:
        return QuotaSummary(
            active=None,
            note="agy CLI not found (install Antigravity CLI or set " + EXECUTABLE_ENV + ")",
        )
    try:
        completed = _run(executable, timeout)
    except subprocess.TimeoutExpired:
        return QuotaSummary(active=None, note=f"agy usage timed out after {timeout:.0f}s")
    except OSError as exc:
        return QuotaSummary(active=None, note=f"agy usage failed: {exc}")
    if completed.returncode != 0:
        lines = (completed.stderr or "").strip().splitlines()
        reason = lines[-1] if lines else f"exit code {completed.returncode}"
        return QuotaSummary(active=None, note=f"agy usage failed: {reason}")
    return parse_usage(completed.stdout)


def parse_usage(text: str) -> QuotaSummary:
    """Parse the `agy usage --json` envelope into quota windows."""
    try:
        payload = json.loads(text)
    except ValueError:
        return QuotaSummary(active=None, note="agy usage returned invalid JSON")
    if not isinstance(payload, dict):
        return QuotaSummary(active=None, note="agy usage returned an unexpected payload")

    status = payload.get("status")
    data = payload.get("command")
    data = data.get("data") if isinstance(data, dict) else None
    groups = data.get("groups") if isinstance(data, dict) else None
    if not isinstance(groups, list):
        response = payload.get("response")
        detail = response.strip() if isinstance(response, str) else status
        return QuotaSummary(active=None, note=f"agy usage: {detail or 'no quota data'}")

    quotas: list[QuotaWindow] = []
    names: list[str] = []
    for group in groups:
        buckets = group.get("buckets") if isinstance(group, dict) else None
        if not isinstance(buckets, list):
            continue
        for bucket in buckets:
            quota = _quota_from_bucket(bucket)
            if quota is None:
                continue
            quotas.append(quota)
        name = group.get("name")
        if isinstance(name, str) and name and name not in names:
            names.append(name)

    if status != "SUCCESS":
        detail = payload.get("response")
        detail = detail.strip() if isinstance(detail, str) and detail.strip() else status
        return QuotaSummary(active=None, note=f"agy usage: {detail or 'unknown error'}")
    if not quotas:
        response = payload.get("response")
        detail = response.strip() if isinstance(response, str) and response.strip() else None
        return QuotaSummary(active=None, note=detail or "agy returned no quota windows")
    # The table shows one window per column, so say which groups exist when the
    # account has more than one - otherwise a second group's quota is invisible.
    note = f"model groups: {', '.join(names)}" if len(names) > 1 else None
    return QuotaSummary(active=True, quotas=quotas, note=note)


def _quota_from_bucket(bucket: object) -> QuotaWindow | None:
    if not isinstance(bucket, dict):
        return None
    fraction = bucket.get("remaining_fraction")
    if not isinstance(fraction, (int, float)) or isinstance(fraction, bool):
        return None
    window = bucket.get("window")
    kind = window if isinstance(window, str) and window else "weekly"
    remaining = min(max(float(fraction), 0.0), 1.0) * 100
    return QuotaWindow(
        kind=kind,
        remaining_percent=round(remaining, 1),
        resets_at=parse_iso(bucket.get("reset_time")),
    )


def iter_usage(home: Path | None = None, since: date | None = None) -> Iterator[UsageRecord]:
    """Yield one usage record per stored model generation."""
    home = home or paths.default_home()
    directory = paths.antigravity_cli_dir(home) / "conversations"
    if not directory.is_dir():
        return
    for db_path in sorted(directory.glob("*.db")):
        yield from _iter_store(db_path, since)


def _iter_store(db_path: Path, since: date | None) -> Iterator[UsageRecord]:
    try:
        connection = sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True)
    except sqlite3.Error:
        return
    try:
        try:
            rows = connection.execute(
                "SELECT g.idx, g.data, s.metadata FROM gen_metadata g "
                "LEFT JOIN steps s ON s.idx = g.idx"
            ).fetchall()
        except sqlite3.Error:
            return
    finally:
        connection.close()
    for _idx, data, metadata in rows:
        record = _record_from_row(db_path, data, metadata, since)
        if record is not None:
            yield record


def _record_from_row(
    db_path: Path, data: object, metadata: object, since: date | None
) -> UsageRecord | None:
    if not isinstance(data, bytes):
        return None
    generation = _parse_generation(data)
    if generation is None:
        return None
    model, counters = generation
    if not any(counters.values()):
        return None
    stamp = _parse_step_time(metadata) if isinstance(metadata, bytes) else None
    day = stamp.date() if stamp is not None else date.min
    if since is not None and (day == date.min or day < since):
        return None
    return UsageRecord(
        date=day,
        source="antigravity",
        plan_id="antigravity",
        model=model,
        input_tokens=counters["input_tokens"],
        output_tokens=counters["output_tokens"],
        reasoning_tokens=counters["reasoning_tokens"],
        cache_read_tokens=counters["cache_read_tokens"],
        requests=1,
    )


# --- protobuf wire format -------------------------------------------------
# The conversation store writes protobuf with no published .proto file. These
# helpers read only the handful of fields below; anything unexpected makes the
# record unreadable instead of guessing.
#
# gen_metadata.data -> field 1 (generation):
#   field 19  model id (text)          field 21  model display name (text)
#   field 4   token counters (varints): 2 = input, 3 = output,
#            5 = cache read, 9 = thinking
# steps.metadata -> field 1 (timestamp): 1 = epoch seconds, 2 = nanoseconds


def _varint(data: bytes, index: int) -> tuple[int, int]:
    value = 0
    shift = 0
    while True:
        if index >= len(data):
            raise ValueError("truncated varint")
        byte = data[index]
        index += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, index
        shift += 7
        if shift > 63:
            raise ValueError("varint too long")


def _fields(data: bytes) -> dict[int, list[int | bytes]]:
    """Split a protobuf message into its fields; fixed-width fields are dropped."""
    fields: dict[int, list[int | bytes]] = {}
    index = 0
    while index < len(data):
        key, index = _varint(data, index)
        number, wire = key >> 3, key & 7
        if number == 0:
            raise ValueError("invalid field number")
        if wire == 0:
            value, index = _varint(data, index)
        elif wire == 2:
            length, index = _varint(data, index)
            if index + length > len(data):
                raise ValueError("truncated field")
            value = data[index : index + length]
            index += length
        elif wire == 1:
            index += 8
            continue
        elif wire == 5:
            index += 4
            continue
        else:
            raise ValueError(f"unsupported wire type {wire}")
        fields.setdefault(number, []).append(value)
    return fields


def _first_bytes(fields: dict[int, list[int | bytes]], number: int) -> bytes | None:
    values = fields.get(number)
    if not values or not isinstance(values[0], bytes):
        return None
    return values[0]


def _first_int(fields: dict[int, list[int | bytes]], number: int) -> int | None:
    values = fields.get(number)
    if not values or not isinstance(values[0], int):
        return None
    return values[0]


def _text(value: bytes | None) -> str | None:
    if value is None:
        return None
    try:
        text = value.decode("utf-8")
    except UnicodeDecodeError:
        return None
    return text if text and text.isprintable() else None


def _parse_generation(data: bytes) -> tuple[str, dict[str, int]] | None:
    try:
        inner = _first_bytes(_fields(data), 1)
        if inner is None:
            return None
        generation = _fields(inner)
        counters = _first_bytes(generation, 4)
        if counters is None:
            return None
        usage = _fields(counters)
    except ValueError:
        return None
    model = _text(_first_bytes(generation, 21)) or _text(_first_bytes(generation, 19))
    return (
        model or "unknown",
        {
            "input_tokens": _first_int(usage, 2) or 0,
            "output_tokens": _first_int(usage, 3) or 0,
            "reasoning_tokens": _first_int(usage, 9) or 0,
            "cache_read_tokens": _first_int(usage, 5) or 0,
        },
    )


def _parse_step_time(data: bytes) -> datetime | None:
    try:
        stamp = _first_bytes(_fields(data), 1)
        if stamp is None:
            return None
        parts = _fields(stamp)
        seconds = _first_int(parts, 1) or 0
        nanos = _first_int(parts, 2) or 0
    except ValueError:
        return None
    if seconds <= 0:
        return None
    try:
        return datetime.fromtimestamp(seconds + nanos / 1_000_000_000, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None
