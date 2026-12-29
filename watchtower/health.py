"""Read-only health reporting for a private Watchtower runtime."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from .config import Config
from .engine import source_interval_minutes
from .state import StateStore
from .delivery import pending


HEALTHY = "healthy"
LATE = "late"
ERROR = "error"
NOT_STARTED = "not_started"
GRACE_MINUTES = 15


@dataclass(frozen=True)
class SourceHealth:
    source_id: str
    status: str
    last_checked_at: str | None
    interval_minutes: int
    coverage_warnings: tuple[str, ...] = ()
    last_item_count: int | None = None
    historical_gap: dict | None = None
    poll_failure_history: tuple[dict, ...] = ()


@dataclass(frozen=True)
class HealthReport:
    entries: tuple[SourceHealth, ...]
    pending_batches: int = 0
    pending_delivery: bool = False

    @property
    def counts(self) -> dict[str, int]:
        return {
            status: sum(entry.status == status for entry in self.entries)
            for status in (HEALTHY, LATE, ERROR, NOT_STARTED)
        }

    @property
    def okay(self) -> bool:
        counts = self.counts
        return bool(self.entries) and not (
            counts[LATE] or counts[ERROR] or counts[NOT_STARTED] or self.pending_delivery or self.pending_batches
        )


def _timestamp(value: object) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def inspect_health(
    config: Config,
    state: StateStore,
    *,
    at: datetime | None = None,
) -> HealthReport:
    """Classify enabled sources without contacting them or changing state."""
    checked_at = at or datetime.now(timezone.utc)
    if checked_at.tzinfo is None:
        checked_at = checked_at.replace(tzinfo=timezone.utc)
    checked_at = checked_at.astimezone(timezone.utc)

    status_state = state.load("_status") or {}
    raw_errors = status_state.get("errors", {})
    error_ids = set(raw_errors) if isinstance(raw_errors, dict) else set()
    historical_gaps = status_state.get("historical_gap_windows", {})
    if not isinstance(historical_gaps, dict):
        historical_gaps = {}
    entries: list[SourceHealth] = []
    for source in config.sources:
        if not source.enabled:
            continue
        interval = source_interval_minutes(source)
        source_state = state.load(source.id) or {}
        raw_last_checked = source_state.get("last_checked_at")
        last_checked = _timestamp(raw_last_checked)
        if source.id in error_ids:
            health = ERROR
        elif last_checked is None:
            health = NOT_STARTED
        elif checked_at > last_checked + timedelta(
            minutes=interval + GRACE_MINUTES
        ):
            health = LATE
        else:
            health = HEALTHY
        entries.append(
            SourceHealth(
                source_id=source.id,
                status=health,
                last_checked_at=(
                    last_checked.isoformat(timespec="seconds")
                    if last_checked is not None
                    else None
                ),
                interval_minutes=interval,
                coverage_warnings=tuple(source_state.get("coverage_warnings", [])),
                last_item_count=source_state.get("last_item_count"),
                historical_gap=source_state.get("historical_gap") or historical_gaps.get(source.id),
                poll_failure_history=tuple(source_state.get("poll_failure_history", [])),
            )
        )
    journal = pending(state)
    remaining = sum(not batch["sent_at"] for batch in journal["batches"]) if journal else 0
    return HealthReport(tuple(entries), remaining, journal is not None)


def render_health(report: HealthReport, *, redacted: bool = False) -> str:
    counts = report.counts
    limited = sum(bool(entry.coverage_warnings) for entry in report.entries)
    outcome = "OK" if report.okay else "NEEDS ATTENTION"
    if limited and report.okay:
        outcome = "LIMITED COVERAGE"
    summary = (
        f"WATCHTOWER STATUS {outcome}; enabled_sources={len(report.entries)} "
        f"healthy={counts[HEALTHY]} late={counts[LATE]} "
        f"errors={counts[ERROR]} not_started={counts[NOT_STARTED]} coverage_limited={limited} "
        f"pending_batches={report.pending_batches} pending_delivery={int(report.pending_delivery)}"
    )
    if redacted:
        return summary
    lines = [summary, "ID\tSTATUS\tSIST KONTROLLERT\tINTERVALL\tHENTET\tDEKNING"]
    status_labels = {
        HEALTHY: "OK",
        LATE: "FORSINKET",
        ERROR: "FEIL",
        NOT_STARTED: "IKKE STARTET",
    }
    for entry in report.entries:
        lines.append(
            f"{entry.source_id}\t{status_labels[entry.status]}\t"
            f"{entry.last_checked_at or '-'}\t{entry.interval_minutes} min\t"
            f"{entry.last_item_count if entry.last_item_count is not None else '-'}\t"
            f"{', '.join(entry.coverage_warnings) or 'ingen registrert begrensning'}"
        )
    gaps = [entry for entry in report.entries if entry.historical_gap]
    if gaps:
        lines.append("HISTORISKE DEKNINGSHULL (IKKE VERIFISERT; IKKE BEVIS PÅ TAP)")
        for entry in gaps:
            gap = entry.historical_gap
            lines.append(f"{entry.source_id}\t{gap.get('first_unverified_at', '-')} → "
                         f"{gap.get('last_recovered_at', '-')}\t"
                         f"{gap.get('incidents', '-')} registrerte avbrudd")
    recovered = [entry for entry in report.entries if entry.poll_failure_history]
    if recovered:
        lines.append("NYLIG GJENOPPRETTEDE KILDEFEIL (IKKE BEVIS PÅ TAP)")
        for entry in recovered:
            for episode in entry.poll_failure_history:
                lines.append(f"{entry.source_id}\t{episode.get('started_at', '-')} → "
                             f"{episode.get('recovered_at', '-')}\t"
                             f"{episode.get('failed_polls', '-')} mislykkede kontroller")
    return "\n".join(lines)
