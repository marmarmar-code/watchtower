from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from typing import Callable
from hashlib import sha256

from requests import RequestException

from .config import Config, MIN_SOURCE_INTERVAL_MINUTES, SourceConfig, source_seen_limit
from .models import Item, NotificationEntry
from . import revisions
from .notifier import Notifier, format_slack_entries
from .state import StateStore
from .delivery import pending, prepare, deliver, record_history
from .sources.common import Source, SourceError, HttpRequestBudget, request_failure_kind
from .sources.regjeringen import RegjeringenSource
from .sources.stortinget import StortingetSource
from .sources.konkurransetilsynet import KonkurransetilsynetSource
from .sources.euronext import EuronextSource
from .sources.doffin import DoffinSource
from .sources.hoyesterett import HoyesterettSource
from .sources.building_cases import BuildingCasesSource
from .sources.research_awards import ResearchAwardsSource
from .sources.brreg import BrregSource
from .sources.rss import RssSource
from .sources.ssb import SsbSource
from .sources.stotte import StotteSource
from .sources.finanstilsynet_short_sale import FinanstilsynetShortSaleSource
from .sources.finanstilsynet_registry import FinanstilsynetRegistrySource
from .sources.patentstyret import PatentstyretSource
from .sources.structured import StructuredSource
from .sources.web_changes import WebChangesSource
from .sources.ssb_data import SsbDataSource
from .sources.public_cases import PublicCasesSource
from .sources.journals import JournalsSource
from .sources.ted_notices import TedNoticesSource
from .sources.account_documents import AccountDocumentsSource
from .sources.press_cases import PressCasesSource
from .sources.eu_merger_decisions import EUMergerDecisionsSource
from .sources.media_database import MediaDatabaseSource
from .sources.production_grants import ProductionGrantsSource
from .sources.consumer_decisions import ConsumerDecisionsSource
from .sources.account_figures import AccountFiguresSource
from .sources.frequency_licences import FrequencyLicencesSource
from .sources.law_gazette import LawGazetteSource
from .sources.efta_procedural_documents import EftaProceduralDocumentsSource
from .sources.bankruptcy_notices import BankruptcyNoticesSource
from .sources.dsa_supervision import DsaSupervisionSource
from .sources.funding_calls import FundingCallsSource
from .sources.company_discovery import CompanyDiscoverySource
from .sources.parliament_vote_discovery import ParliamentVoteDiscoverySource


SOURCE_TYPES: dict[str, type[Source]] = {
    "company_discovery": CompanyDiscoverySource,
    "parliament_vote_discovery": ParliamentVoteDiscoverySource,
    "eu_merger_decisions": EUMergerDecisionsSource,
    "media_database": MediaDatabaseSource,
    "production_grants": ProductionGrantsSource,
    "consumer_decisions": ConsumerDecisionsSource,
    "account_figures": AccountFiguresSource,
    "frequency_licences": FrequencyLicencesSource,
    "law_gazette": LawGazetteSource,
    "efta_procedural_documents": EftaProceduralDocumentsSource,
    "bankruptcy_notices": BankruptcyNoticesSource,
    "dsa_supervision": DsaSupervisionSource,
    "funding_calls": FundingCallsSource,
    "account_documents": AccountDocumentsSource,
    "press_cases": PressCasesSource,
    "public_cases": PublicCasesSource,
    "journals": JournalsSource,
    "ted_notices": TedNoticesSource,
    "json_records": StructuredSource,
    "csv_records": StructuredSource,
    "web_page": WebChangesSource,
    "web_links": WebChangesSource,
    "ssb_data": SsbDataSource,
    "regjeringen": RegjeringenSource,
    "stortinget": StortingetSource,
    "konkurransetilsynet": KonkurransetilsynetSource,
    "euronext": EuronextSource,
    "doffin": DoffinSource,
    "hoyesterett": HoyesterettSource,
    "building_cases": BuildingCasesSource,
    "research_awards": ResearchAwardsSource,
    "brreg": BrregSource,
    "rss": RssSource,
    "ssb": SsbSource,
    "stotte": StotteSource,
    "finanstilsynet_short_sale": FinanstilsynetShortSaleSource,
    "finanstilsynet_registry": FinanstilsynetRegistrySource,
    "patentstyret": PatentstyretSource,
}

_STATUS_FIELDS = ("checked_sources", "baselined_sources", "alerts", "errors", "error_streaks", "warnings", "retry_after", "error_since", "error_last_failed_at", "recovery_gaps", "historical_gap_windows")
_LAST_CHECKED_FIELD = "last_checked_at"
DEFAULT_SOURCE_INTERVAL_MINUTES = 60
MAX_DETAILED_ALERTS_PER_RUN = 32


def failure_retry_minutes(streak: int, interval_minutes: int = 60) -> int:
    """Poll an unhealthy source less often without disabling it."""
    if streak <= 1:
        return 5
    if streak == 2:
        return 15
    return max(60, interval_minutes)



@dataclass
class Alert:
    source: SourceConfig
    item: Item
    change: str
    matched_terms: tuple[str, ...]


@dataclass
class RunResult:
    checked_sources: int
    baselined_sources: int
    alerts: int
    errors: dict[str, str]
    warnings: dict[str, list[str]] = field(default_factory=dict)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def build_source(config: SourceConfig) -> Source:
    cls = SOURCE_TYPES.get(config.kind)
    if cls is None:
        raise ValueError(f"unsupported source kind: {config.kind}")
    return cls(config)


def _safe_error(exc: Exception) -> str:
    # Streamed response reads can fail after the shared request wrapper
    # returns. Keep the same bounded classification, not raw network detail.
    if isinstance(exc, RequestException):
        return f"RequestException: {request_failure_kind(exc)}"
    message = " ".join(str(exc).split())[:160]
    return type(exc).__name__ if not message else f"{type(exc).__name__}: {message}"


def _should_save_status(previous: dict | None, current: dict) -> bool:
    if previous is None:
        return True
    if any(previous.get(field) != current.get(field) for field in _STATUS_FIELDS):
        return True
    previous_day = str(previous.get("last_run_at") or "")[:10]
    current_day = str(current.get("last_run_at") or "")[:10]
    return not previous_day or previous_day != current_day


def _state_for_evaluation(source: SourceConfig, previous: dict | None) -> dict | None:
    if (
        previous is not None
        and source.options.get("rebaseline_empty_state") is True
        and not previous.get("seen")
    ):
        return None
    if previous is not None:
        _validate_source_state(previous)
    return previous


def _validate_source_state(previous: dict) -> None:
    seen = previous.get("seen")
    order = previous.get("order")
    if previous.get("initialized") is not True:
        raise ValueError("invalid source state schema")
    if not isinstance(seen, dict) or any(
        not isinstance(key, str) or not isinstance(value, str)
        for key, value in seen.items()
    ):
        raise ValueError("invalid source state schema")
    if not isinstance(order, list) or any(not isinstance(key, str) for key in order):
        raise ValueError("invalid source state schema")


def source_interval_minutes(source: SourceConfig) -> int:
    raw = source.options.get("interval_minutes", DEFAULT_SOURCE_INTERVAL_MINUTES)
    if isinstance(raw, bool):
        raise ValueError("interval_minutes must be an integer")
    try:
        interval = int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError("interval_minutes must be an integer") from exc
    if interval < MIN_SOURCE_INTERVAL_MINUTES:
        raise ValueError(
            f"interval_minutes must be at least {MIN_SOURCE_INTERVAL_MINUTES}"
        )
    return interval


def _source_is_due(
    source: SourceConfig,
    previous: dict | None,
    *,
    at: datetime,
    retry_after: str | None = None,
) -> bool:
    # A failed check must not make the last successful timestamp a reason
    # to retry every five-minute scheduler tick.
    if retry_after is not None:
        try:
            retry = datetime.fromisoformat(retry_after.replace("Z", "+00:00"))
            if retry.tzinfo is None:
                raise ValueError("missing retry timezone")
        except (TypeError, ValueError) as exc:
            raise ValueError("invalid private retry deadline") from exc
        return at >= retry
    if previous is None:
        return True
    last_value = previous.get(_LAST_CHECKED_FIELD)
    if not last_value:
        return True
    try:
        last_checked = datetime.fromisoformat(str(last_value).replace("Z", "+00:00"))
    except ValueError:
        return True
    if last_checked.tzinfo is None:
        last_checked = last_checked.replace(tzinfo=timezone.utc)
    return at >= last_checked + timedelta(minutes=source_interval_minutes(source))


def _alert_id(alert: Alert) -> str:
    return sha256("\0".join((
        alert.source.id, alert.item.key, alert.item.content_hash(), alert.change,
    )).encode()).hexdigest()


def _audit_rows(alerts: list[Alert], *, detected_at: str) -> list[dict]:
    return [
        {
            "detected_at": detected_at,
            "source_id": alert.source.id,
            "item_key": alert.item.key,
            "change": alert.change,
            "alert_id": _alert_id(alert),
            "title": alert.item.title[:1000], "url": alert.item.url,
            "published": alert.item.published, "matched_terms": list(alert.matched_terms),
            "details": list(_bounded_details(alert.item)),
            "delivery": "summary" if len(alerts) > MAX_DETAILED_ALERTS_PER_RUN else "detail",
        }
        for alert in alerts
    ]


def _save_alert_audit(state: StateStore, alerts: list[Alert], *, sent_at: str) -> None:
    record_history(state, [
        {**row, "sent_at": sent_at} for row in _audit_rows(alerts, detected_at=sent_at)
    ])


def _suppress_recent_replays(
    state: StateStore,
    alerts: list[Alert],
    *,
    at: datetime,
    window: timedelta = timedelta(hours=24),
) -> list[Alert]:
    """Block identical alert receipts from being re-sent after state drift."""
    audit = state.load("_alert_audit") or {}
    entries = audit.get("entries", [])
    if not isinstance(entries, list):
        raise ValueError("invalid private alert audit")
    cutoff = at.astimezone(timezone.utc) - window
    recent: set[str] = set()
    for row in entries:
        if not isinstance(row, dict):
            raise ValueError("invalid private alert audit")
        alert_id = row.get("alert_id")
        raw_time = row.get("sent_at") or row.get("detected_at")
        if not isinstance(alert_id, str) or not isinstance(raw_time, str):
            continue
        try:
            sent = datetime.fromisoformat(raw_time.replace("Z", "+00:00"))
        except ValueError:
            continue
        if sent.tzinfo is None:
            sent = sent.replace(tzinfo=timezone.utc)
        if sent >= cutoff:
            recent.add(alert_id)
    return [alert for alert in alerts if _alert_id(alert) not in recent]


def _group_related_alerts(alerts: list[Alert]) -> list[Alert]:
    """Collapse records with the same source-provided group key into one alert."""
    groups: dict[tuple[str, str, str], list[Alert]] = {}
    sequence: list[Alert | tuple[str, str, str]] = []
    for alert in alerts:
        group_key = str(alert.item.metadata.get("group_key") or "").strip()
        if not group_key:
            sequence.append(alert)
            continue
        key = (alert.source.id, alert.change, group_key)
        if key not in groups:
            groups[key] = []
            sequence.append(key)
        groups[key].append(alert)

    result: list[Alert] = []
    for entry in sequence:
        if isinstance(entry, Alert):
            result.append(entry)
            continue
        members = groups[entry]
        if len(members) == 1:
            result.append(members[0])
            continue
        first = members[0]
        titles = tuple(dict.fromkeys(member.item.title for member in members))
        details = [f"{len(members)} dokumenter i samme sak."]
        details.extend(titles[:4])
        if len(titles) > 4:
            details.append(f"+ {len(titles) - 4} flere")
        fingerprint = sha256(
            "\0".join(sorted(_alert_id(member) for member in members)).encode()
        ).hexdigest()
        synthetic = replace(
            first.item,
            key=f"group:{entry[2]}",
            title=f"{titles[0]} (+{len(members) - 1} relaterte dokumenter)",
            alert_details=tuple(details),
            fingerprint=fingerprint,
        )
        matched = tuple(dict.fromkeys(
            term for member in members for term in member.matched_terms
        ))[:8]
        result.append(Alert(first.source, synthetic, first.change, matched))
    return result


def _unique_web_link_alerts(alerts: list[Alert]) -> list[Alert]:
    """Send an identical new link once when monitored lists overlap in a run.

    Source histories remain independent. Different content, revisions and other
    adapters are deliberately preserved; this is not cross-run deduplication.
    """
    seen = set()
    result = []
    for alert in alerts:
        if alert.source.kind == "web_links" and alert.change == "new":
            # Hash without the per-list source ID, without changing stored items.
            identity = (alert.item.url, alert.item.key,
                        replace(alert.item, source_id="").content_hash())
            if identity in seen:
                continue
            seen.add(identity)
        result.append(alert)
    return result


def run(
    config: Config,
    state: StateStore,
    notifier: Notifier | None,
    *,
    dry_run: bool = False,
    respect_intervals: bool = False,
    run_at: datetime | None = None,
    source_factory: Callable[[SourceConfig], Source] = build_source,
) -> RunResult:
    if not dry_run and pending(state):
        restored = deliver(state, notifier, provider=config.notifications.provider)
        return RunResult(restored["checked_sources"], restored["baselined_sources"],
                         restored["alerts"], restored["errors"], restored.get("warnings", {}))
    checked = 0
    baselined = 0
    alerts: list[Alert] = []
    previous_status = state.load("_status") or {}
    enabled_ids = {source.id for source in config.sources if source.enabled}
    prior_errors = previous_status.get("errors", {})
    if not isinstance(prior_errors, dict):
        raise ValueError("invalid private status errors")
    errors = {
        key: value for key, value in prior_errors.items()
        if key in enabled_ids
    }
    prior_streaks = previous_status.get("error_streaks", {})
    if not isinstance(prior_streaks, dict) or any(
        not isinstance(key, str)
        or type(value) is not int
        or value < 1
        for key, value in prior_streaks.items()
    ):
        raise ValueError("invalid private status error streaks")
    error_streaks = {
        key: value for key, value in prior_streaks.items()
        if key in enabled_ids and key in errors
    }
    previous_retry = previous_status.get("retry_after", {})
    if not isinstance(previous_retry, dict) or any(
        not isinstance(key, str) or not isinstance(value, str)
        for key, value in previous_retry.items()
    ):
        raise ValueError("invalid private retry deadlines")
    retry_after = {
        key: value for key, value in previous_retry.items()
        if key in enabled_ids and key in errors
    }
    previous_since = previous_status.get("error_since", {})
    if not isinstance(previous_since, dict) or any(
        not isinstance(key, str) or not isinstance(value, str)
        for key, value in previous_since.items()
    ):
        raise ValueError("invalid private failure start times")
    error_since = {
        key: value for key, value in previous_since.items()
        if key in enabled_ids and key in errors
    }
    previous_failed_at = previous_status.get("error_last_failed_at", {})
    if not isinstance(previous_failed_at, dict) or any(
        not isinstance(key, str) or not isinstance(value, str)
        for key, value in previous_failed_at.items()
    ):
        raise ValueError("invalid private last failed poll times")
    error_last_failed_at = {
        key: value for key, value in previous_failed_at.items()
        if key in enabled_ids and key in errors
    }
    warnings: dict[str, list[str]] = {}
    recovery_gaps: dict[str, int] = {}
    # Preserve evidence of historical gaps beyond the one-run notification.
    # Keep bounded per-source history as an envelope and a count; it is not
    # proof of lost events or proof that every point in the envelope was down.
    prior_gaps = previous_status.get("historical_gap_windows", {})
    if not isinstance(prior_gaps, dict) or any(
        not isinstance(value, dict)
        or not isinstance(value.get("first_unverified_at"), str)
        or not isinstance(value.get("last_recovered_at"), str)
        or type(value.get("incidents")) is not int or value["incidents"] < 1
        for value in prior_gaps.values()
    ):
        raise ValueError("invalid private historical gap history")
    historical_gaps = dict(prior_gaps)
    staged: dict[str, dict] = {}
    request_budget = HttpRequestBudget()
    started_at = run_at or datetime.now(timezone.utc)
    if started_at.tzinfo is None:
        started_at = started_at.replace(tzinfo=timezone.utc)
    checked_at = started_at.astimezone(timezone.utc).isoformat(timespec="seconds")

    for source_config in config.sources:
        if not source_config.enabled:
            continue
        try:
            old_state = state.load(source_config.id)
            # Source state is committed with the successful snapshot before
            # the aggregate status. Recover its history if a run died between
            # those writes. A later successful poll must not erase evidence.
            saved_gap = (old_state or {}).get("historical_gap")
            if saved_gap is not None:
                if (not isinstance(saved_gap, dict)
                        or not isinstance(saved_gap.get("first_unverified_at"), str)
                        or not isinstance(saved_gap.get("last_recovered_at"), str)
                        or type(saved_gap.get("incidents")) is not int
                        or saved_gap["incidents"] < 1):
                    raise ValueError("invalid private source gap history")
                previous_gap = historical_gaps.get(source_config.id, {})
                if saved_gap["last_recovered_at"] >= previous_gap.get("last_recovered_at", ""):
                    historical_gaps[source_config.id] = saved_gap
            evaluation_state = _state_for_evaluation(source_config, old_state)
            if old_state and old_state.get("coverage_warnings"):
                warnings[source_config.id] = old_state["coverage_warnings"]
            if respect_intervals and not _source_is_due(
                source_config,
                old_state,
                at=started_at,
                retry_after=retry_after.get(source_config.id),
            ):
                continue
            source = source_factory(source_config)
            if isinstance(source, Source):
                source.request_budget = request_budget
            items = source.fetch_with_state(old_state)
            source_warnings = list(getattr(source, "coverage_warnings", []))
            seen_limit = source_seen_limit(source_config, config.max_seen_per_source)
            if seen_limit > 0 and len({item.key for item in items}) > seen_limit:
                source_warnings.append("seen_history_limit")
            checked += 1
            next_state, source_alerts, was_baseline = evaluate(
                source_config,
                items,
                evaluation_state,
                max_seen=config.max_seen_per_source,
            )
            augment_state = getattr(source, "augment_state", None)
            next_state = augment_state(next_state) if callable(augment_state) else next_state
            next_state = dict(next_state)
            next_state[_LAST_CHECKED_FIELD] = checked_at
            next_state["last_item_count"] = len(items)
            next_state["coverage_warnings"] = source_warnings
            # Recovery restores the current snapshot, but does not guarantee
            # every event published during a long interruption was retained.
            if old_state and not was_baseline:
                raw_last_success = old_state.get(_LAST_CHECKED_FIELD)
                if isinstance(raw_last_success, str):
                    try:
                        last_success = datetime.fromisoformat(raw_last_success.replace("Z", "+00:00"))
                        if last_success.tzinfo is not None:
                            elapsed = started_at - last_success.astimezone(timezone.utc)
                            # Missing two expected checks can leave a history gap
                            # well before 24 hours on frequently polled sources.
                            # Also detect a silent scheduler interruption even
                            # when no failed source check was recorded. Keep the
                            # legacy 24-hour ceiling for a recorded source failure.
                            threshold = max(60, 2 * source_interval_minutes(source_config))
                            if source_config.id in errors:
                                threshold = min(24 * 60, threshold)
                            if elapsed >= timedelta(minutes=threshold):
                                missing_hours = int(elapsed.total_seconds() // 3600)
                                recovery_gaps[source_config.id] = missing_hours
                                prior_gap = historical_gaps.get(source_config.id, {})
                                # Finalization after a crash can repeat the
                                # same recovery. Do not increment it twice.
                                if prior_gap.get("last_recovered_at") != checked_at:
                                    historical_gaps[source_config.id] = {
                                        "first_unverified_at": prior_gap.get(
                                            "first_unverified_at", last_success.astimezone(timezone.utc).isoformat(timespec="seconds")),
                                        "last_recovered_at": checked_at,
                                        "incidents": prior_gap.get("incidents", 0) + 1,
                                    }
                    except ValueError:
                        pass
            # A short observed failure may recover before the historical-gap
            # threshold. Preserve bounded timing/count evidence separately:
            # success is not evidence that the interruption never happened.
            failure_history = list((old_state or {}).get("poll_failure_history", []))
            failure_start = error_since.get(source_config.id)
            if source_config.id in errors and failure_start:
                # Source state is saved before aggregate status. If finalization
                # is retried, the same start already identifies the incident.
                if not failure_history or failure_history[-1]["started_at"] != failure_start:
                    failure_history.append({
                        "started_at": failure_start,
                        "recovered_at": checked_at,
                        "failed_polls": error_streaks.get(source_config.id, 1),
                    })
            if failure_history:
                next_state["poll_failure_history"] = failure_history[-8:]
            if source_config.id in historical_gaps:
                next_state["historical_gap"] = historical_gaps[source_config.id]
            errors.pop(source_config.id, None)
            error_streaks.pop(source_config.id, None)
            retry_after.pop(source_config.id, None)
            error_since.pop(source_config.id, None)
            error_last_failed_at.pop(source_config.id, None)
            warnings.pop(source_config.id, None)
            if source_warnings:
                warnings[source_config.id] = source_warnings
            staged[source_config.id] = next_state
            alerts.extend(source_alerts)
            if was_baseline:
                baselined += 1
        except Exception as exc:
            error = _safe_error(exc)
            if source_config.id in errors:
                error_streaks[source_config.id] = error_streaks.get(source_config.id, 1) + 1
            else:
                error_streaks[source_config.id] = 1
            errors[source_config.id] = error
            error_since.setdefault(source_config.id, checked_at)
            error_last_failed_at[source_config.id] = checked_at
            deadline = started_at + timedelta(minutes=failure_retry_minutes(
                error_streaks[source_config.id], source_interval_minutes(source_config)
            ))
            if isinstance(exc, SourceError) and exc.retry_not_before is not None:
                deadline = max(deadline, exc.retry_not_before)
            # Round up if the server's deadline carries fractional seconds.
            if deadline.microsecond:
                deadline = deadline.replace(microsecond=0) + timedelta(seconds=1)
            retry_after[source_config.id] = deadline.isoformat(timespec="seconds")

    alerts = _unique_web_link_alerts(alerts)
    alerts = _suppress_recent_replays(state, alerts, at=started_at)
    alerts = _group_related_alerts(alerts)
    if dry_run:
        return RunResult(checked, baselined, len(alerts), errors, warnings)

    status = {
        "last_run_at": now_iso(), "checked_sources": checked,
        "baselined_sources": baselined, "alerts": len(alerts),
        "errors": errors, "error_streaks": error_streaks,
        "retry_after": retry_after, "error_since": error_since,
        "error_last_failed_at": error_last_failed_at,
        "recovery_gaps": recovery_gaps, "historical_gap_windows": historical_gaps, "warnings": warnings,
    }
    if alerts:
        if notifier is None:
            raise RuntimeError("alerts pending but notifier is not configured")
        prepare(
            state, provider=config.notifications.provider,
            entries=notification_entries(alerts), rows=_audit_rows(alerts, detected_at=checked_at),
            staged=staged, status=status,
            summary=format_alert_surge(alerts) if len(alerts) > MAX_DETAILED_ALERTS_PER_RUN else None,
        )
        deliver(state, notifier, provider=config.notifications.provider)
        return RunResult(checked, baselined, len(alerts), errors, warnings)
    for source_id, next_state in staged.items():
        state.save(source_id, next_state)
    if _should_save_status(state.load("_status"), status):
        state.save("_status", status)
    return RunResult(checked, baselined, len(alerts), errors, warnings)


def evaluate(
    source: SourceConfig,
    items: list[Item],
    previous: dict | None,
    *,
    max_seen: int,
) -> tuple[dict, list[Alert], bool]:
    max_seen = source_seen_limit(source, max_seen)
    seen = dict(previous.get("seen", {})) if previous else {}
    previous_order = list(previous.get("order", [])) if previous else []
    baseline = previous is None
    alerts: list[Alert] = []

    order: list[str] = []
    order_keys: set[str] = set()
    for key in previous_order:
        if key in seen and key not in order_keys:
            order.append(key)
            order_keys.add(key)
    for key in seen:
        if key not in order_keys:
            order.append(key)
            order_keys.add(key)

    latest: dict[str, tuple[int, Item]] = {}
    for index, item in enumerate(items):
        latest[item.key] = (index, item)
    unique_items = [item for _, item in sorted(latest.values(), key=lambda pair: pair[0])]

    snapshots = dict((previous or {}).get(revisions.STATE_KEY, {}))

    move_to_end: list[str] = []
    moved: set[str] = set()
    for item in unique_items:
        compatible_digests = item.compatible_content_hashes()
        digest = compatible_digests[0]
        old_digest = seen.get(item.key)
        if old_digest is None:
            change = "new"
        elif old_digest in compatible_digests:
            change = "unchanged"
        else:
            change = "updated"
        current_snapshot = revisions.snapshot(source.kind, item)
        if current_snapshot is not None:
            prior_snapshot = snapshots.get(item.key)
            if old_digest is not None:
                # A digest cannot tell us the old text or whether only a list's
                # timestamps changed. Enrich that legacy record quietly once.
                if prior_snapshot is None or prior_snapshot == current_snapshot:
                    change = "unchanged"
                else:
                    change = "updated"
            item = replace(item, alert_details=revisions.details(prior_snapshot, current_snapshot))
            snapshots[item.key] = current_snapshot
        candidate = change == "new" or (change == "updated" and source.alert_on_update)
        if (
            not baseline
            and not item.suppress_alert
            and candidate
            and source.filters.matches(item.searchable_text())
        ):
            alerts.append(Alert(source, item, change, _matched_terms(source, item.searchable_text())))
        seen[item.key] = digest

        if change != "unchanged" or item.key not in order_keys:
            if item.key not in moved:
                move_to_end.append(item.key)
                moved.add(item.key)

    if moved:
        order = [key for key in order if key not in moved]
        order.extend(move_to_end)

    if max_seen > 0 and len(order) > max_seen:
        # Prefer evicting records outside the current result. An unchanged
        # record may remain visible for a long time; forgetting it while
        # retaining absent records makes the next poll report it as new.
        excess = len(order) - max_seen
        drop = [key for key in order if key not in latest][:excess]
        if len(drop) < excess:
            drop.extend([key for key in order if key in latest][:excess - len(drop)])
        dropped = set(drop)
        order = [key for key in order if key not in dropped]
        for key in drop:
            seen.pop(key, None)
            snapshots.pop(key, None)

    if (
        previous is not None
        and previous.get("initialized") is True
        and previous.get("seen") == seen
        and previous.get("order") == order
        and previous.get(revisions.STATE_KEY, {}) == snapshots
    ):
        return dict(previous), alerts, baseline

    next_state = {
        "initialized": True,
        "updated_at": now_iso(),
        "seen": seen,
        "order": order,
    }
    if snapshots:
        next_state[revisions.STATE_KEY] = snapshots
    return next_state, alerts, baseline


def _matched_terms(source: SourceConfig, text: str) -> tuple[str, ...]:
    return source.filters.matched_terms(text)[:8]


def _bounded_details(item: Item) -> tuple[str, ...]:
    details: list[str] = []
    title = " ".join(item.title.split()).casefold()
    redundant_labels = {"ny registrering", "endret registrering"}
    for value in item.alert_details:
        cleaned = " ".join(str(value).split())
        if not cleaned:
            continue
        folded = cleaned.casefold()
        if folded in redundant_labels:
            continue
        if folded == title or folded in {
            f"title: {title}",
            f"tittel: {title}",
            f"offentlig tittel: {title}",
        }:
            continue
        details.append(cleaned[:500])
        if len(details) >= 8:
            break
    return tuple(details)


def _presentation_value(source: SourceConfig, name: str, default: str = "") -> str:
    value = source.options.get(name, default)
    return value.strip() if isinstance(value, str) and value.strip() else default


def notification_entries(alerts: list[Alert]) -> tuple[NotificationEntry, ...]:
    return tuple(
        NotificationEntry(
            source_label=alert.source.label,
            status="NY" if alert.change == "new" else "OPPDATERT",
            title=alert.item.title,
            url=alert.item.url,
            published=alert.item.published,
            matched_terms=alert.matched_terms,
            details=_bounded_details(alert.item),
            priority=_presentation_value(alert.source, "priority", "NORMAL").upper(),
            category=_presentation_value(alert.source, "category"),
            summary=str(alert.item.metadata.get("summary") or "").strip()[:500],
            group_key=str(alert.item.metadata.get("group_key") or "").strip(),
        )
        for alert in alerts
    )


def format_alert_surge(alerts: list[Alert]) -> str:
    counts: dict[tuple[str, str], int] = {}
    for alert in alerts:
        status = "NY" if alert.change == "new" else "OPPDATERT"
        key = (alert.source.label, status)
        counts[key] = counts.get(key, 0) + 1

    lines = [
        "WATCHTOWER · SIKKERHETSSTOPP",
        f"{len(alerts)} varsler ble registrert i én kjøring.",
        (
            "Detaljutsendingen ble erstattet med denne oppsummeringen "
            f"fordi sikkerhetsgrensen er {MAX_DETAILED_ALERTS_PER_RUN} varsler."
        ),
        "Fordeling:",
    ]
    for (source_label, status), count in sorted(
        counts.items(),
        key=lambda entry: (entry[0][0].casefold(), entry[0][1]),
    ):
        lines.append(f"• {source_label} · {status}: {count}")
    lines.append(
        "Hele trefflisten lagres i privat state/_latest_alerts.json etter vellykket utsending. "
        "Se den private driftsveiledningen for å lese trefflisten."
    )
    return "\n".join(lines)


def format_slack(alerts: list[Alert]) -> str:
    """Compatibility formatter used by tests and custom integrations."""
    return format_slack_entries(notification_entries(alerts))
