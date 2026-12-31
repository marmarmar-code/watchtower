from __future__ import annotations

from collections.abc import Mapping

DEFAULT_FAILURE_THRESHOLD = 2


def reportable_failures(
    before: Mapping[str, object], current: Mapping[str, object], *,
    threshold: int = DEFAULT_FAILURE_THRESHOLD,
) -> tuple[str, ...]:
    """Return source IDs newly crossing the operational alert threshold."""
    if threshold < 1:
        raise ValueError("failure threshold must be positive")
    errors = current.get("errors", {})
    previous_streaks = before.get("error_streaks", {})
    streaks = current.get("error_streaks", {})
    if not all(isinstance(value, dict) for value in (errors, previous_streaks, streaks)):
        return ()
    return tuple(sorted(
        source_id
        for source_id in errors
        if type(previous_streaks.get(source_id, 0)) is int
        and type(streaks.get(source_id)) is int
        and previous_streaks.get(source_id, 0) < threshold <= streaks[source_id]
    ))


def recovered_failures(
    before: Mapping[str, object],
    current: Mapping[str, object],
    *,
    threshold: int = DEFAULT_FAILURE_THRESHOLD,
) -> tuple[str, ...]:
    """Return previously reportable incidents that are now healthy."""
    if threshold < 1:
        raise ValueError("failure threshold must be positive")
    previous_errors = before.get("errors", {})
    current_errors = current.get("errors", {})
    previous_streaks = before.get("error_streaks", {})
    if (
        not isinstance(previous_errors, dict)
        or not isinstance(current_errors, dict)
        or not isinstance(previous_streaks, dict)
    ):
        return ()
    return tuple(sorted(
        source_id
        for source_id in set(previous_errors) - set(current_errors)
        if previous_streaks.get(source_id, 0) >= threshold
    ))


def summarize_sources(source_ids, *, max_names: int = 5) -> str:
    """Group repeated source families without conflating unrelated errors."""
    import re
    sources = sorted(set(source_ids))
    if not sources:
        return "ingen"
    families = {}
    individuals = []
    for source in sources:
        match = re.fullmatch(r"(.+)_([0-9]{9})_v([0-9]+)", source)
        if match:
            families.setdefault((match.group(1), match.group(3)), []).append(source)
        else:
            individuals.append(source)
    parts = []
    for (prefix, version), members in sorted(families.items()):
        if len(members) >= 4:
            label = "BRREG-regnskapstall" if prefix == "account_figures" else prefix.replace("_", " ")
            parts.append(f"{label} ({len(members)} kilder)")
        else:
            individuals.extend(members)
    parts.extend(sorted(individuals))
    if len(parts) > max_names:
        return ", ".join(parts[:max_names]) + f" + {len(parts) - max_names} andre"
    return ", ".join(parts)


def coverage_transitions(
    before: Mapping[str, object],
    current: Mapping[str, object],
) -> tuple[dict[str, tuple[str, ...]], dict[str, tuple[str, ...]]]:
    """New and resolved limitations, not routine repeats of known warnings."""
    previous = before.get("warnings", {})
    latest = current.get("warnings", {})
    if not isinstance(previous, dict) or not isinstance(latest, dict):
        return {}, {}
    def normalise(mapping):
        return {
            key: set(values)
            for key, values in mapping.items()
            if isinstance(key, str) and isinstance(values, list)
            and all(isinstance(value, str) for value in values)
        }
    old = normalise(previous)
    new = normalise(latest)
    added, cleared = {}, {}
    for key in sorted(set(old) | set(new)):
        if delta := new.get(key, set()) - old.get(key, set()):
            added[key] = tuple(sorted(delta))
        if delta := old.get(key, set()) - new.get(key, set()):
            cleared[key] = tuple(sorted(delta))
    return added, cleared


def reportable_escalations(
    before: Mapping[str, object],
    current: Mapping[str, object],
    *,
    now: str,
    after_hours: int = 24,
) -> tuple[str, ...]:
    """Escalate a long-running outage once, when it first crosses the age threshold."""
    from datetime import datetime, timedelta, timezone

    errors = current.get("errors", {})
    since = current.get("error_since", {})
    previous_streaks = before.get("error_streaks", {})
    current_streaks = current.get("error_streaks", {})
    previous_failed_at = before.get("error_last_failed_at", {})
    current_failed_at = current.get("error_last_failed_at", {})
    if not all(isinstance(data, dict) for data in (
        errors, since, previous_streaks, current_streaks, previous_failed_at, current_failed_at
    )):
        return ()

    def timestamp(value):
        if not isinstance(value, str):
            return None
        try:
            result = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return result.astimezone(timezone.utc) if result.tzinfo is not None else None
        except ValueError:
            return None

    cutoff = timedelta(hours=after_hours)
    result = []
    for source in errors:
        # Compare actual failures, not scheduler ticks or successful polls of
        # other sources. The last failed time survives a skipped retry.
        prev_count = previous_streaks.get(source, 0)
        now_count = current_streaks.get(source, 0)
        if (
            type(prev_count) is not int or type(now_count) is not int
            or now_count <= prev_count
        ):
            continue
        started = timestamp(since.get(source))
        # Legacy states have no per-source failed time. Use the old comparison
        # once, rather than re-alerting for every already-old incident.
        older = timestamp(previous_failed_at.get(source, before.get("last_run_at")))
        at = timestamp(current_failed_at.get(source, now))
        if started is None or older is None or at is None:
            continue
        if older - started < cutoff <= at - started:
            result.append(source)
    return tuple(sorted(result))
