"""CodeBuddy Code (Tencent) local transcript usage.

CodeBuddy Code writes one JSONL transcript per session under
`~/.codebuddy/projects/<project>/<session>.jsonl`. Every model step carries a
`usage` block plus the model that answered it, so `usage --plan codebuddy` can
report tokens the same way the Claude transcripts do.

There is no balance to read: the CLI never calls a quota, credit or billing
endpoint, and neither the login state nor the transcripts hold a plan tier. A
free account therefore shows up as usage-only in `status`, with an explanation
in the Note column instead of a number nobody can verify.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import date
from pathlib import Path

from .. import paths
from ..models import UsageRecord
from ..parsing import ms_to_datetime, positive_int

PLAN_ID = "codebuddy"
SOURCE = "codebuddy"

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
