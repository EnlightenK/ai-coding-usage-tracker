"""Collection of plan statuses across remote APIs and local OAuth state."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from queue import Empty, Queue
from threading import Thread

from . import paths, store
from .discovery import DiscoveredPlan, discover_plans
from .models import PlanStatus, QuotaWindow, SubscriptionInfo, has_usable_quota
from .parsing import age_text, parse_iso
from .providers import (
    antigravity,
    claude,
    claude_limits,
    claude_profile,
    codebuddy,
    codex,
    minimax,
    qoder,
    volcano,
    zai,
)

DEFAULT_CACHE_TTL = 300.0
# How long the main thread waits on the result queue before checking for a
# pending Ctrl+C. Short enough that an interrupt lands within a blink.
_JOIN_POLL = 0.1
# Note fragments that describe the rate-limit capture. Rows cached before the
# age moved to display time carry them - with the age frozen at write time -
# so they are dropped when the live capture is overlaid.
CAPTURE_NOTE_PREFIXES = (
    "rate limits as of ",
    "rate limits refreshed via ",
    "stale capture (",
    "open a Claude Code session to refresh",
)


def collect_statuses(
    home: Path | None = None,
    *,
    max_cache_age: float = DEFAULT_CACHE_TTL,
    refresh: bool = False,
    snapshot: bool = True,
) -> list[PlanStatus]:
    """Build the current status for every discovered plan, checked in parallel.

    Fresh results from the last `max_cache_age` seconds are served from the
    local store; `refresh` bypasses the cache read (a fresh fetch still
    updates both the cache and the status snapshots). `snapshot=False` keeps
    the cache fresh but writes no status history, which is what a watch loop
    wants: it re-reads local captures every few seconds and would otherwise
    record a snapshot row per tick.
    """
    home = home or paths.default_home()
    plans = discover_plans(home)
    results: list[PlanStatus | None] = [None] * len(plans)
    if not refresh:
        for index, plan in enumerate(plans):
            if plan.plan_id in qoder.PLAN_IDS:
                # Read from local logs in milliseconds; a cached row could only
                # hide a newer snapshot, as it once did for the Claude capture.
                continue
            hit = store.cached_status(home, plan.plan_id, max_cache_age)
            if hit is None:
                continue
            payload, stored_at = hit
            cached = _status_from_payload(payload)
            if cached is None:
                continue
            age = age_text(datetime.now(tz=timezone.utc) - stored_at)
            cached.note = f"{cached.note}; cached {age} ago" if cached.note else f"cached {age} ago"
            if cached.plan_id == "claude-code":
                _overlay_claude_limits(cached, home)
            results[index] = cached
    missing = [plan for plan, result in zip(plans, results, strict=True) if result is None]
    if missing:
        fetched = _fetch_statuses(missing, home)
        store.record_status(home, fetched, snapshot=snapshot)
        fetched_by_id = {status.plan_id: status for status in fetched}
        for index, plan in enumerate(plans):
            if results[index] is None and plan.plan_id in fetched_by_id:
                results[index] = fetched_by_id[plan.plan_id]
    return [status for status in results if status is not None]


def _fetch_statuses(plans: list[DiscoveredPlan], home: Path) -> list[PlanStatus]:
    """Check plans in parallel, returning one row per plan that answered.

    Daemon threads and a queue rather than a ThreadPoolExecutor. The executor
    joins every worker when its `with` block exits, so Ctrl+C arriving while a
    slow provider is still answering would only be delivered after that
    provider's request timed out, and its non-daemon workers would hold the
    process open even then. Here the main thread waits on a queue with a short
    timeout, which is a bytecode-level loop Python can deliver the interrupt
    to; the workers are daemons, so a half-finished check dies with the process
    instead of being waited for.
    """
    finished: Queue[PlanStatus | None] = Queue()

    def run(plan: DiscoveredPlan) -> None:
        finished.put(_safe_status_for_plan(plan, home))

    workers = [
        Thread(target=run, args=(plan,), name=f"status-{plan.plan_id}", daemon=True)
        for plan in plans
    ]
    for worker in workers:
        worker.start()
    results: list[PlanStatus] = []
    for _ in plans:
        while True:
            try:
                status = finished.get(timeout=_JOIN_POLL)
            except Empty:
                continue
            if status is not None:
                results.append(status)
            break
    return results


def _overlay_claude_limits(status: PlanStatus, home: Path) -> None:
    """Re-read the Claude rate limits over a status row served from the cache.

    The quota windows come from a local snapshot file, not from the network,
    so caching them in the status store buys nothing and can only hide a newer
    capture - which is what made `refresh-claude` invisible to `status` for
    the whole cache TTL.
    """
    status.quotas = claude.cached_quotas(home)
    status.quotas_captured_at = claude_limits.captured_at(home)
    status.quotas_source = claude_limits.captured_source(home) if status.quotas else None
    status.note = _without_capture_phrase(status.note)


def _without_capture_phrase(note: str | None) -> str | None:
    """Drop a stored capture phrase from a cached note.

    The caller renders a live one from `quotas_captured_at`; leaving the
    stored copy in place would print two ages for the same capture.
    """
    if not note:
        return note
    kept = [part for part in note.split("; ") if not part.startswith(CAPTURE_NOTE_PREFIXES)]
    return "; ".join(kept) or None


def _status_from_payload(payload: dict) -> PlanStatus | None:
    """Rebuild a PlanStatus from its cached JSON payload, else None."""
    try:
        subscription = payload.get("subscription")
        if isinstance(subscription, dict):
            subscription = SubscriptionInfo(
                plan_type=subscription.get("plan_type"),
                valid_until=parse_iso(subscription.get("valid_until")),
                days_left=subscription.get("days_left"),
                email=subscription.get("email"),
                status=subscription.get("status"),
                billing=subscription.get("billing"),
                source=subscription.get("source"),
                auth_valid_until=parse_iso(subscription.get("auth_valid_until")),
                auth_days_left=subscription.get("auth_days_left"),
            )
        quotas = [
            QuotaWindow(
                kind=quota.get("kind") or "",
                remaining_percent=quota.get("remaining_percent"),
                resets_at=parse_iso(quota.get("resets_at")),
                used=quota.get("used"),
                total=quota.get("total"),
            )
            for quota in payload.get("quotas") or []
            if isinstance(quota, dict)
        ]
        return PlanStatus(
            plan_id=payload["plan_id"],
            provider=payload["provider"],
            name=payload["name"],
            region=payload.get("region"),
            auth_kind=payload["auth_kind"],
            configured=bool(payload.get("configured")),
            active=payload.get("active"),
            subscription=subscription,  # type: ignore[arg-type]
            quotas=quotas,
            note=payload.get("note"),
            quotas_captured_at=parse_iso(payload.get("quotas_captured_at")),
            quotas_source=payload.get("quotas_source"),
        )
    except (KeyError, TypeError, AttributeError):
        return None


def _safe_status_for_plan(plan: DiscoveredPlan, home: Path) -> PlanStatus:
    """Fetch one plan's status, degrading an unexpected failure to a note row.

    Each plan runs in its own worker, and an exception escaping one would cost
    that plan its row and skip the snapshot write for the rest, so a single
    plan blowing up - a provider answering in a shape nobody anticipated -
    degrades to one note row instead.
    """
    try:
        return _status_for_plan(plan, home)
    except Exception as exc:  # A broken plan must not sink the whole command.
        return PlanStatus(
            plan_id=plan.plan_id,
            provider=plan.provider,
            name=plan.name,
            region=plan.region,
            auth_kind=plan.auth_kind,
            configured=bool(plan.key_sources),
            active=None,
            note=f"status unavailable: {exc}",
        )


def _status_for_plan(plan: DiscoveredPlan, home: Path) -> PlanStatus:
    configured = bool(plan.key_sources)
    if plan.plan_id in ("minimax-cn", "minimax-intl"):
        return _minimax_status(plan, configured)
    if plan.plan_id == "glm-intl":
        if not configured or not plan.api_key:
            return PlanStatus(
                plan_id=plan.plan_id,
                provider=plan.provider,
                name=plan.name,
                region=plan.region,
                auth_kind=plan.auth_kind,
                configured=False,
                active=None,
                note="not configured",
            )
        quota = zai.fetch_limits(plan.api_key)
        return PlanStatus(
            plan_id=plan.plan_id,
            provider=plan.provider,
            name=plan.name,
            region=plan.region,
            auth_kind=plan.auth_kind,
            configured=True,
            active=quota.active,
            subscription=quota.subscription,
            quotas=quota.quotas,
            note=quota.note,
        )
    if plan.plan_id == "antigravity":
        quota = antigravity.fetch_quota(home)
        return PlanStatus(
            plan_id=plan.plan_id,
            provider=plan.provider,
            name=plan.name,
            region=plan.region,
            auth_kind=plan.auth_kind,
            configured=configured,
            active=quota.active,
            quotas=quota.quotas,
            note=quota.note,
        )
    if plan.plan_id == "claude-code":
        subscription, subscription_note = claude.subscription_state(home)
        quotas = claude.cached_quotas(home)
        note = None
        if not has_usable_quota(quotas) and claude_limits.load_session_key(home):
            success, refresh_note = claude_limits.refresh_from_api(home)
            if success:
                quotas = claude.cached_quotas(home)
            else:
                note = f"session refresh failed: {refresh_note}"
        # Read after any refresh above, so it describes the snapshot in hand.
        captured = claude_limits.captured_at(home)
        if not quotas and note is None and captured is None:
            note = "rate limits appear once the statusline capture runs in a session"
        subscription_note = _claude_subscription_note(subscription, subscription_note)
        note = "; ".join(part for part in (note, subscription_note) if part) or None
        return PlanStatus(
            plan_id=plan.plan_id,
            provider=plan.provider,
            name=plan.name,
            region=plan.region,
            auth_kind=plan.auth_kind,
            configured=configured,
            active=True if configured else None,
            subscription=subscription,
            quotas=quotas,
            note=note,
            quotas_captured_at=captured,
            quotas_source=claude_limits.captured_source(home) if quotas else None,
        )
    if plan.plan_id == "chatgpt-codex":
        subscription = codex.subscription_status(home)
        quotas = []
        note = None
        if configured:
            try:
                quotas = codex.fetch_quotas(home)
                if not quotas:
                    note = "Codex returned no active quota windows"
            except codex.CodexAppServerError as exc:
                # Subscription claims remain useful on a VPS even when the CLI
                # is not installed yet or a login refresh needs attention.
                note = f"live Codex limits unavailable: {exc}"
        return PlanStatus(
            plan_id=plan.plan_id,
            provider=plan.provider,
            name=plan.name,
            region=plan.region,
            auth_kind=plan.auth_kind,
            configured=configured,
            active=True if configured else None,
            subscription=subscription,
            quotas=quotas,
            note=note,
        )
    if plan.plan_id == codebuddy.PLAN_ID:
        # The CLI reports no allowance, so a balance exists only when the user
        # opted in with ~/.codebuddy/plan-credits-auth; without it the row is
        # usage-only and says so.
        balance = codebuddy.latest_credits(home)
        subscription = None
        if balance is not None and balance.plan_name:
            subscription = SubscriptionInfo(
                plan_type=balance.plan_name,
                valid_until=None,
                days_left=None,
                source=f"{codebuddy.SOURCE} billing",
            )
        return PlanStatus(
            plan_id=plan.plan_id,
            provider=plan.provider,
            name=plan.name,
            region=plan.region,
            auth_kind=plan.auth_kind,
            configured=configured,
            active=None,
            subscription=subscription,
            quotas=codebuddy.quota_windows(balance) if balance else [],
            note=codebuddy.credits_note(home, balance),
            quotas_captured_at=balance.captured_at if balance else None,
            quotas_source=codebuddy.SOURCE if balance else None,
        )
    if plan.plan_id in qoder.PLAN_IDS:
        return _qoder_status(plan, home, configured)
    if plan.plan_id == volcano.PLAN_ID:
        quota = volcano.fetch_status(home)
        return PlanStatus(
            plan_id=plan.plan_id,
            provider=plan.provider,
            name=plan.name,
            region=plan.region,
            auth_kind=plan.auth_kind,
            configured=configured,
            active=quota.active,
            subscription=quota.subscription,
            quotas=quota.quotas,
            note=quota.note,
        )
    raise ValueError(f"unknown plan: {plan.plan_id}")


def _qoder_status(plan: DiscoveredPlan, home: Path, configured: bool) -> PlanStatus:
    """Credit balances from the newest quota response in the CLI's run logs."""
    snapshot = qoder.latest_snapshot(home, plan.plan_id)
    if snapshot is None:
        return PlanStatus(
            plan_id=plan.plan_id,
            provider=plan.provider,
            name=plan.name,
            region=plan.region,
            auth_kind=plan.auth_kind,
            configured=configured,
            active=None,
            note=qoder.missing_note(home, plan.plan_id),
        )
    quota = qoder.parse_quota_usage(snapshot.payload)
    note = "; ".join(
        part
        for part in (quota.note, qoder.stale_note(home, plan.plan_id, snapshot.captured_at))
        if part
    )
    return PlanStatus(
        plan_id=plan.plan_id,
        provider=plan.provider,
        name=plan.name,
        region=plan.region,
        auth_kind=plan.auth_kind,
        configured=configured,
        active=quota.active,
        subscription=quota.subscription,
        quotas=quota.quotas,
        note=note or None,
        quotas_captured_at=snapshot.captured_at,
        quotas_source=qoder.SOURCE,
    )


def _claude_subscription_note(
    subscription: SubscriptionInfo | None, profile_note: str | None
) -> str | None:
    """Explain anything about the Claude subscription the table cannot show."""
    parts: list[str] = []
    if subscription is not None:
        if subscription.valid_until is not None:
            parts.append(f"Claude Code trial ends {subscription.valid_until.date().isoformat()}")
        if claude_profile.status_is_concerning(subscription.status, subscription.billing):
            parts.append(f"subscription {subscription.status}")
        elif subscription.source == "local credentials":
            parts.append("plan tier from local credentials (profile unavailable)")
    if profile_note:
        parts.append(profile_note)
    return "; ".join(parts) or None


def _minimax_status(plan: DiscoveredPlan, configured: bool) -> PlanStatus:
    if not configured or not plan.api_key:
        return PlanStatus(
            plan_id=plan.plan_id,
            provider=plan.provider,
            name=plan.name,
            region=plan.region,
            auth_kind=plan.auth_kind,
            configured=False,
            active=None,
            note="not configured",
        )
    remains = minimax.fetch_remains(plan.api_key, plan.api_host or "")
    return PlanStatus(
        plan_id=plan.plan_id,
        provider=plan.provider,
        name=plan.name,
        region=plan.region,
        auth_kind=plan.auth_kind,
        configured=True,
        active=remains.active,
        quotas=remains.quotas,
        note=remains.note,
    )
