from __future__ import annotations

import tempfile
from datetime import datetime, timedelta, timezone
import unittest
from pathlib import Path
from unittest.mock import Mock

from bs4 import BeautifulSoup

from watchtower.cli import result_exit_code
from watchtower.config import Config, FilterRule, SourceConfig, load_config
from watchtower.engine import (
    Alert,
    SOURCE_TYPES,
    RunResult,
    _save_alert_audit,
    _should_save_status,
    _state_for_evaluation,
    _suppress_recent_replays,
    _group_related_alerts,
    evaluate,
    format_slack,
    run,
)
from watchtower.models import Item
from watchtower.incidents import reportable_failures, recovered_failures
from watchtower.runtime_safety import validate_runtime
from watchtower.sources.common import SourceError
from watchtower.sources.doffin import _item as doffin_item
from watchtower.sources.euronext import _listview_items
from watchtower.state import StateStore


class CoreTests(unittest.TestCase):
    def source(self, **kwargs):
        return SourceConfig(
            id="x", kind="regjeringen", label="Test",
            filters=kwargs.pop("filters", FilterRule(include_any=("alpha-rule",))),
            **kwargs,
        )

    def item(self, title="Alpha-rule endres", text=""):
        return Item("x", "1", title, "https://example.test/1", text=text)

    def test_filter_requires_private_match(self):
        rule = FilterRule(include_any=("alpha-rule", "bravo-rule"), exclude_any=("blocked-rule",))
        self.assertTrue(rule.matches("Ny sak om alpha-rule"))
        self.assertFalse(rule.matches("bravo-rule blocked-rule"))
        self.assertFalse(rule.matches("Noe helt annet"))

    def test_short_terms_default_to_whole_word_matching(self):
        rule = FilterRule(include_any=("QX",))
        self.assertTrue(rule.matches("Ny satsing på QX i organisasjonen"))
        self.assertTrue(rule.matches("QX-basert verktøy"))
        self.assertFalse(rule.matches("AQX-verktøy"))
        self.assertFalse(rule.matches("aqxsystem"))

    def test_explicit_substring_mode_preserves_legacy_matching(self):
        rule = FilterRule(include_any=("QX",), match_mode="substring")
        self.assertTrue(rule.matches("AQX-verktøy"))

    def test_first_run_is_silent_baseline(self):
        state, alerts, baseline = evaluate(self.source(), [self.item()], None, max_seen=100)
        self.assertTrue(baseline)
        self.assertEqual([], alerts)
        self.assertIn("1", state["seen"])

    def test_new_matching_item_alerts_after_baseline(self):
        old, _, _ = evaluate(self.source(), [self.item("Gammel alpha-rule")], None, max_seen=100)
        items = [self.item("Gammel alpha-rule"), Item("x", "2", "Ny alpha-rule-sak", "https://example.test/2")]
        _, alerts, baseline = evaluate(self.source(), items, old, max_seen=100)
        self.assertFalse(baseline)
        self.assertEqual(1, len(alerts))
        self.assertEqual("new", alerts[0].change)

    def test_seen_limit_below_current_feed_is_reported(self):
        source = self.source(options={"max_seen_per_source": 1})
        fetched = Mock()
        fetched.fetch_with_state.return_value = [
            self.item(),
            Item("x", "2", "Alpha-rule 2", "https://example.test/2"),
        ]
        fetched.coverage_warnings = []
        fetched.augment_state.side_effect = lambda value: value
        with tempfile.TemporaryDirectory() as tmp:
            state = StateStore(tmp)
            result = run(Config((source,)), state, None, source_factory=lambda _: fetched)
            self.assertFalse(result.errors)
            self.assertEqual({"x": ["seen_history_limit"]}, result.warnings)
            self.assertEqual(["seen_history_limit"], state.load("x")["coverage_warnings"])
            self.assertEqual(1, len(state.load("x")["seen"]))
            self.assertEqual(0, result.alerts)
            fetched.fetch_with_state.return_value = [fetched.fetch_with_state.return_value[-1]]
            result = run(Config((source,)), state, None, source_factory=lambda _: fetched)
            self.assertEqual({}, result.warnings)
            self.assertEqual([], state.load("x")["coverage_warnings"])
            self.assertEqual(0, result.alerts)

    def test_unchanged_source_preserves_existing_state_timestamp(self):
        old, _, _ = evaluate(self.source(), [self.item()], None, max_seen=100)
        next_state, alerts, baseline = evaluate(self.source(), [self.item()], old, max_seen=100)
        self.assertFalse(baseline)
        self.assertEqual([], alerts)
        self.assertEqual(old, next_state)

    def test_update_can_be_disabled(self):
        source = self.source(alert_on_update=False)
        old, _, _ = evaluate(source, [self.item("Alpha-rule A")], None, max_seen=100)
        _, alerts, _ = evaluate(source, [self.item("Alpha-rule B")], old, max_seen=100)
        self.assertEqual([], alerts)

    def test_duplicate_key_does_not_create_false_update_alerts(self):
        source = self.source()
        first = self.item("Alpha-rule variant A")
        second = self.item("Alpha-rule variant B")
        old, baseline_alerts, baseline = evaluate(source, [first, second], None, max_seen=100)
        self.assertTrue(baseline)
        self.assertEqual([], baseline_alerts)

        next_state, alerts, next_baseline = evaluate(source, [first, second], old, max_seen=100)
        self.assertFalse(next_baseline)
        self.assertEqual([], alerts)
        self.assertEqual(old, next_state)

    def test_empty_state_can_be_explicitly_rebaselined(self):
        source = self.source(options={"rebaseline_empty_state": True})
        empty = {"initialized": True, "seen": {}, "order": [], "updated_at": "old"}
        populated = {"initialized": True, "seen": {"1": "hash"}, "order": ["1"]}
        self.assertIsNone(_state_for_evaluation(source, empty))
        self.assertEqual(populated, _state_for_evaluation(source, populated))

    def test_status_is_saved_on_change_or_new_utc_day(self):
        previous = {
            "last_run_at": "2026-08-21T08:00:00+00:00",
            "checked_sources": 6,
            "baselined_sources": 0,
            "alerts": 0,
            "errors": {},
        }
        same_day = dict(previous, last_run_at="2026-08-21T12:00:00+00:00")
        next_day = dict(previous, last_run_at="2026-08-22T00:05:00+00:00")
        changed = dict(same_day, errors={"example-source": "SourceError"})
        self.assertFalse(_should_save_status(previous, same_day))
        self.assertTrue(_should_save_status(previous, next_day))
        self.assertTrue(_should_save_status(previous, changed))

    def test_successful_alert_is_written_to_private_audit(self):
        class StaticSource:
            def __init__(self, items):
                self.items = items

            def fetch_with_state(self, previous):
                return self.items

        source = self.source()
        config = Config((source,), max_seen_per_source=100)
        current = [self.item("Old alpha-rule item")]
        notifier = Mock()

        with tempfile.TemporaryDirectory() as tmp:
            state = StateStore(tmp)
            factory = lambda _: StaticSource(current)
            run(config, state, notifier, source_factory=factory)
            self.assertIsNone(state.load("_alert_audit"))

            current.append(Item("x", "2", "New alpha-rule item", "https://example.test/2"))
            result = run(config, state, notifier, source_factory=factory)

            self.assertEqual(1, result.alerts)
            notifier.send.assert_called_once()
            audit = state.load("_alert_audit")
            self.assertIsNotNone(audit)
            assert audit is not None
            self.assertEqual(1, len(audit["entries"]))
            entry = audit["entries"][0]
            self.assertTrue({"sent_at", "source_id", "item_key", "change"}.issubset(entry))
            self.assertEqual("New alpha-rule item", entry["title"])
            self.assertEqual("https://example.test/2", entry["url"])
            self.assertEqual("detail", entry["delivery"])
            self.assertEqual(64, len(entry["alert_id"]))
            self.assertEqual([entry], state.load("_latest_alerts")["entries"])
            self.assertEqual("x", entry["source_id"])
            self.assertEqual("2", entry["item_key"])
            self.assertEqual("new", entry["change"])

    def test_failed_slack_delivery_is_not_audited(self):
        class StaticSource:
            def __init__(self, items):
                self.items = items

            def fetch_with_state(self, previous):
                return self.items

        source = self.source()
        config = Config((source,), max_seen_per_source=100)
        old = self.item("Old alpha-rule item")

        with tempfile.TemporaryDirectory() as tmp:
            state = StateStore(tmp)
            run(config, state, Mock(), source_factory=lambda _: StaticSource([old]))
            failing_notifier = Mock()
            failing_notifier.send.side_effect = RuntimeError("delivery failed")
            items = [old, Item("x", "2", "New alpha-rule item", "https://example.test/2")]

            with self.assertRaisesRegex(RuntimeError, "delivery failed"):
                run(config, state, failing_notifier, source_factory=lambda _: StaticSource(items))

            self.assertIsNone(state.load("_alert_audit"))

    def test_corrupt_source_state_does_not_stop_other_sources(self):
        class EmptySource:
            def fetch_with_state(self, previous):
                return []

        sources = (
            self.source(),
            SourceConfig(
                id="y",
                kind="regjeringen",
                filters=FilterRule(match_all=True),
            ),
        )
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "x.json").write_text("not JSON", encoding="utf-8")
            result = run(
                Config(sources),
                StateStore(tmp),
                None,
                dry_run=True,
                source_factory=lambda _: EmptySource(),
            )

        self.assertEqual(1, result.checked_sources)
        self.assertEqual({"x"}, set(result.errors))

    def test_malformed_source_state_fails_closed_before_fetch(self):
        source = self.source()
        fetch = Mock()
        fetch.fetch_with_state.return_value = []
        with tempfile.TemporaryDirectory() as tmp:
            StateStore(tmp).save("x", {})
            result = run(
                Config((source,)),
                StateStore(tmp),
                None,
                dry_run=True,
                source_factory=lambda _: fetch,
            )

        self.assertIn("invalid source state schema", result.errors["x"])
        fetch.fetch_with_state.assert_not_called()

    def test_interruption_does_not_commit_partially_staged_source_state(self):
        first = Mock()
        first.fetch_with_state.return_value = []
        first.augment_state.side_effect = lambda value: value
        first.coverage_warnings = []
        interrupted = Mock()
        interrupted.fetch_with_state.side_effect = KeyboardInterrupt
        sources = (
            self.source(),
            SourceConfig(id="y", kind="regjeringen", filters=FilterRule(match_all=True)),
        )

        with tempfile.TemporaryDirectory() as tmp:
            state = StateStore(tmp)
            with self.assertRaises(KeyboardInterrupt):
                run(
                    Config(sources),
                    state,
                    None,
                    source_factory=lambda config: first if config.id == "x" else interrupted,
                )
            self.assertIsNone(state.load("x"))
            self.assertIsNone(state.load("_status"))

    def test_source_error_streak_persists_until_same_source_recovers(self):
        source = self.source(options={"interval_minutes": 10})
        failed = Mock()
        failed.fetch_with_state.side_effect = TimeoutError("synthetic timeout")
        healthy = Mock()
        healthy.fetch_with_state.return_value = []
        healthy.augment_state.side_effect = lambda value: value
        healthy.coverage_warnings = []

        with tempfile.TemporaryDirectory() as tmp:
            state = StateStore(tmp)
            first = run(Config((source,)), state, None, source_factory=lambda _: failed)
            self.assertEqual(1, state.load("_status")["error_streaks"]["x"])
            self.assertIn("x", first.errors)

            changed_failure = Mock()
            changed_failure.fetch_with_state.side_effect = TimeoutError("different message, same outage")
            second = run(Config((source,)), state, None, source_factory=lambda _: changed_failure)
            self.assertEqual(2, state.load("_status")["error_streaks"]["x"])
            self.assertIn("different message", second.errors["x"])

            recovered = run(Config((source,)), state, None, source_factory=lambda _: healthy)
            self.assertEqual({}, state.load("_status")["error_streaks"])
            self.assertEqual({}, recovered.errors)

    def test_failed_source_respects_backoff_and_recovers_without_rebaseline(self):
        source = self.source(options={"interval_minutes": 10})
        failing = Mock()
        failing.fetch_with_state.side_effect = TimeoutError("upstream unavailable")
        healthy = Mock()
        healthy.fetch_with_state.return_value = []
        healthy.augment_state.side_effect = lambda value: value
        healthy.coverage_warnings = []
        origin = datetime(2026, 10, 6, 10, 0, tzinfo=timezone.utc)

        with tempfile.TemporaryDirectory() as tmp:
            state = StateStore(tmp)
            config = Config((source,))
            def check(minutes, factory):
                return run(config, state, None, respect_intervals=True,
                           run_at=origin + timedelta(minutes=minutes),
                           source_factory=lambda _: factory)

            check(0, failing)
            first = state.load("_status")
            self.assertEqual(1, first["error_streaks"]["x"])
            self.assertEqual(origin.isoformat(), first["error_last_failed_at"]["x"])
            self.assertEqual((origin + timedelta(minutes=5)).isoformat(timespec="seconds"),
                             first["retry_after"]["x"])
            check(1, failing)
            self.assertEqual(1, failing.fetch_with_state.call_count)
            check(5, failing)
            self.assertEqual(2, failing.fetch_with_state.call_count)
            self.assertEqual(2, state.load("_status")["error_streaks"]["x"])
            check(10, failing)
            self.assertEqual(2, failing.fetch_with_state.call_count)
            self.assertEqual((origin + timedelta(minutes=5)).isoformat(),
                             state.load("_status")["error_last_failed_at"]["x"])
            check(20, failing)
            self.assertEqual(3, failing.fetch_with_state.call_count)
            self.assertEqual((origin + timedelta(minutes=80)).isoformat(timespec="seconds"),
                             state.load("_status")["retry_after"]["x"])
            check(25, healthy)
            self.assertEqual(0, healthy.fetch_with_state.call_count)
            check(80, healthy)
            self.assertEqual(1, healthy.fetch_with_state.call_count)
            self.assertNotIn("x", state.load("_status")["errors"])
            self.assertEqual({}, state.load("_status")["retry_after"])
            self.assertEqual({}, state.load("_status")["error_last_failed_at"])
            check(85, healthy)
            self.assertEqual(1, healthy.fetch_with_state.call_count)
            check(90, healthy)
            self.assertEqual(2, healthy.fetch_with_state.call_count)

    def test_existing_failure_without_retry_deadline_is_retried_and_migrated(self):
        source = self.source(options={"interval_minutes": 60})
        failing = Mock()
        failing.fetch_with_state.side_effect = TimeoutError("synthetic")
        with tempfile.TemporaryDirectory() as tmp:
            state = StateStore(tmp)
            state.save("_status", {
                "errors": {"x": "TimeoutError: old"},
                "error_streaks": {"x": 1300},
                "last_run_at": "2026-10-06T09:00:00+00:00",
            })
            state.save("x", {"initialized": True, "seen": {}, "order": [], "last_checked_at": "2026-09-30T09:00:00+00:00"})
            moment = datetime(2026, 10, 6, 10, 0, tzinfo=timezone.utc)
            run(Config((source,)), state, None,
                respect_intervals=True, run_at=moment, source_factory=lambda _: failing)
            self.assertEqual(1, failing.fetch_with_state.call_count)
            self.assertEqual(1301, state.load("_status")["error_streaks"]["x"])
            self.assertEqual((moment + timedelta(minutes=60)).isoformat(timespec="seconds"),
                             state.load("_status")["retry_after"]["x"])

    def test_provider_retry_deadline_and_regular_interval_survive_scheduler_ticks(self):
        source = self.source(options={"interval_minutes": 360})
        moment = datetime(2026, 10, 6, 10, tzinfo=timezone.utc)
        deadline = moment + timedelta(hours=8, microseconds=1)
        failing = Mock()
        failing.fetch_with_state.side_effect = SourceError("HTTP 429", retry_not_before=deadline)
        with tempfile.TemporaryDirectory() as tmp:
            state = StateStore(tmp)
            config = Config((source,))
            run(config, state, None, respect_intervals=True, run_at=moment, source_factory=lambda _: failing)
            self.assertEqual("2026-10-06T18:00:01+00:00", state.load("_status")["retry_after"]["x"])
            run(config, state, None, respect_intervals=True, run_at=moment+timedelta(hours=3),
                source_factory=lambda _: failing)
            self.assertEqual(1, failing.fetch_with_state.call_count)
            failing.fetch_with_state.side_effect = SourceError("HTTP 403")
            for offset in (timedelta(hours=8, seconds=1), timedelta(hours=8, minutes=15, seconds=1)):
                run(config, state, None, respect_intervals=True, run_at=moment+offset,
                    source_factory=lambda _: failing)
            self.assertEqual("2026-10-07T00:15:01+00:00", state.load("_status")["retry_after"]["x"])

    def test_long_outage_recovery_flags_unverified_history_once(self):
        source = self.source(options={"interval_minutes": 10})
        healthy = Mock()
        healthy.fetch_with_state.return_value = []
        healthy.augment_state.side_effect = lambda value: value
        healthy.coverage_warnings = []
        now = datetime(2026, 10, 6, 10, 0, tzinfo=timezone.utc)
        previous = now - timedelta(hours=72)
        with tempfile.TemporaryDirectory() as tmp:
            state = StateStore(tmp)
            state.save("x", {
                "initialized": True, "seen": {}, "order": [],
                "last_checked_at": previous.isoformat(),
            })
            state.save("_status", {
                "errors": {"x": "TimeoutError: outage"},
                "error_streaks": {"x": 12},
                "error_since": {"x": previous.isoformat()},
                "retry_after": {"x": (now - timedelta(minutes=5)).isoformat()},
            })
            run(Config((source,)), state, None,
                respect_intervals=True, run_at=now,
                source_factory=lambda _: healthy)
            status = state.load("_status")
            self.assertEqual({"x": 72}, status["recovery_gaps"])
            self.assertEqual({}, status["errors"])
            run(Config((source,)), state, None,
                respect_intervals=True, run_at=now + timedelta(minutes=10),
                source_factory=lambda _: healthy)
            self.assertEqual({}, state.load("_status")["recovery_gaps"])
            self.assertEqual({"x": {"first_unverified_at": previous.isoformat(),
                                   "last_recovered_at": now.isoformat(), "incidents": 1}},
                             state.load("_status")["historical_gap_windows"])
            # A crash after source-state saving but before aggregate status
            # saving cannot erase the already committed recovery history.
            private = state.load("_status")
            private.pop("historical_gap_windows")
            state.save("_status", private)
            run(Config((source,)), state, None, respect_intervals=True,
                run_at=now+timedelta(minutes=11), source_factory=lambda _: healthy)
            self.assertEqual(1, state.load("_status")["historical_gap_windows"]["x"]["incidents"])
            # A later failure and recovery extends the record rather than erasing it.
            failing = Mock()
            failing.fetch_with_state.side_effect = SourceError("synthetic")
            run(Config((source,)), state, None, run_at=now+timedelta(hours=1),
                source_factory=lambda _: failing)
            recovered = now+timedelta(hours=30)
            run(Config((source,)), state, None, run_at=recovered, source_factory=lambda _: healthy)
            gap = state.load("_status")["historical_gap_windows"]["x"]
            self.assertEqual(previous.isoformat(), gap["first_unverified_at"])
            self.assertEqual(recovered.isoformat(), gap["last_recovered_at"])
            self.assertEqual(2, gap["incidents"])


    def test_short_poll_failures_remain_visible_after_recovery(self):
        source = self.source(options={"interval_minutes": 60})
        healthy = Mock()
        healthy.fetch_with_state.return_value = []
        healthy.augment_state.side_effect = lambda value: value
        healthy.coverage_warnings = []
        failing = Mock()
        failing.fetch_with_state.side_effect = SourceError("synthetic")
        start = datetime(2026, 10, 6, 10, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            state = StateStore(directory)
            config = Config((source,))
            def poll(offset, adapter):
                return run(config, state, None, run_at=start + timedelta(minutes=offset),
                           respect_intervals=True, source_factory=lambda _: adapter)
            poll(0, healthy)
            poll(60, failing)
            poll(65, failing)
            pending_status = state.load("_status")
            result = poll(80, healthy)
            self.assertEqual(0, result.alerts)
            self.assertEqual({}, state.load("_status")["errors"])
            self.assertEqual({}, state.load("_status")["recovery_gaps"])
            expected = [{"started_at": (start + timedelta(minutes=60)).isoformat(),
                         "recovered_at": (start + timedelta(minutes=80)).isoformat(),
                         "failed_polls": 2}]
            self.assertEqual(expected, state.load("x")["poll_failure_history"])
            # Simulate state committed before aggregate status during recovery.
            # The incident must not be duplicated by the next successful poll.
            state.save("_status", pending_status)
            poll(85, healthy)
            self.assertEqual(expected, state.load("x")["poll_failure_history"])
            for i in range(10):
                failure = 150 + i * 70
                poll(failure, failing)
                poll(failure + 5, healthy)
            history = state.load("x")["poll_failure_history"]
            self.assertEqual(8, len(history))
            self.assertEqual(1, history[-1]["failed_polls"])
            self.assertEqual((start + timedelta(minutes=150 + 9 * 70 + 5)).isoformat(),
                             history[-1]["recovered_at"])
            self.assertEqual({}, state.load("_status")["errors"])

    def test_recovery_gap_threshold_tracks_source_cadence_and_silent_interruptions(self):
        now = datetime(2026, 10, 6, 10, tzinfo=timezone.utc)
        # (poll interval, time since last success, previous error, expected hours)
        cases = [(5, 59, True, None), (5, 60, True, 1),
                 (60, 119, True, None), (60, 120, True, 2),
                 (360, 719, True, None), (360, 720, True, 12),
                 (1440, 1440, True, 24), (1440, 1440, False, None),
                 (60, 120, False, 2), (1440, 2880, False, 48)]
        for interval, elapsed, prior_error, expected in cases:
            with self.subTest(interval=interval, elapsed=elapsed, error=prior_error):
                source = self.source(options={"interval_minutes": interval})
                healthy = Mock()
                healthy.fetch_with_state.return_value = []
                healthy.augment_state.side_effect = lambda value: value
                healthy.coverage_warnings = []
                previous = now - timedelta(minutes=elapsed)
                with tempfile.TemporaryDirectory() as tmp:
                    state = StateStore(tmp)
                    state.save("x", {"initialized": True, "seen": {}, "order": [],
                                     "last_checked_at": previous.isoformat()})
                    if prior_error:
                        state.save("_status", {"errors": {"x": "SourceError: synthetic"},
                                              "error_streaks": {"x": 1}})
                    result = run(Config((source,)), state, None, run_at=now,
                                 source_factory=lambda _: healthy)
                    status = state.load("_status")
                    self.assertEqual({} if expected is None else {"x": expected},
                                     status["recovery_gaps"])
                    self.assertEqual(0, result.alerts)
                    if expected is not None:
                        self.assertEqual({"first_unverified_at": previous.isoformat(),
                                          "last_recovered_at": now.isoformat(),
                                          "incidents": 1},
                                         state.load("x")["historical_gap"])
                    else:
                        self.assertNotIn("historical_gap", state.load("x"))

    def test_source_failure_does_not_discard_other_successful_source_state(self):
        healthy = Mock()
        healthy.fetch_with_state.return_value = []
        healthy.augment_state.side_effect = lambda value: value
        healthy.coverage_warnings = []
        failed = Mock()
        failed.fetch_with_state.side_effect = TimeoutError("synthetic timeout")
        sources = (
            self.source(),
            SourceConfig(id="y", kind="regjeringen", filters=FilterRule(match_all=True)),
        )

        with tempfile.TemporaryDirectory() as tmp:
            state = StateStore(tmp)
            result = run(
                Config(sources),
                state,
                None,
                source_factory=lambda config: healthy if config.id == "x" else failed,
            )

            self.assertIsNotNone(state.load("x"))
            self.assertIsNone(state.load("y"))
            self.assertIn("TimeoutError", result.errors["y"])

    def test_private_alert_audit_is_bounded(self):
        source = self.source()
        alerts = [
            Alert(source, Item("x", str(index), "Alpha", f"https://example.test/{index}"), "new", ())
            for index in range(501)
        ]
        with tempfile.TemporaryDirectory() as tmp:
            state = StateStore(tmp)
            _save_alert_audit(state, alerts, sent_at="2026-08-24T08:00:00+00:00")
            audit = state.load("_alert_audit")
            self.assertIsNotNone(audit)
            assert audit is not None
            self.assertEqual(500, len(audit["entries"]))
            self.assertEqual("1", audit["entries"][0]["item_key"])
            self.assertEqual("500", audit["entries"][-1]["item_key"])


    def test_recent_identical_alert_is_suppressed_but_changed_content_is_not(self):
        source = self.source()
        original = Alert(source, self.item("Alpha-rule item"), "new", ("alpha-rule",))
        changed = Alert(
            source,
            Item("x", "1", "Alpha-rule item", "https://example.test/1", text="changed"),
            "updated",
            ("alpha-rule",),
        )
        with tempfile.TemporaryDirectory() as tmp:
            state = StateStore(tmp)
            sent_at = "2026-09-24T08:00:00+00:00"
            _save_alert_audit(state, [original], sent_at=sent_at)
            at = datetime.fromisoformat("2026-09-24T12:00:00+00:00")
            self.assertEqual([], _suppress_recent_replays(state, [original], at=at))
            self.assertEqual([changed], _suppress_recent_replays(state, [changed], at=at))

    def test_related_records_are_grouped_without_merging_unrelated_alerts(self):
        source = self.source()
        first = Alert(
            source,
            Item(
                "x", "1", "Document 1", "https://example.test/1",
                metadata={"group_key": "case:123"},
            ),
            "new",
            ("alpha-rule",),
        )
        second = Alert(
            source,
            Item(
                "x", "2", "Document 2", "https://example.test/2",
                metadata={"group_key": "case:123"},
            ),
            "new",
            ("alpha-rule",),
        )
        separate = Alert(source, self.item("Alpha-rule separate"), "new", ("alpha-rule",))
        grouped = _group_related_alerts([first, second, separate])
        self.assertEqual(2, len(grouped))
        self.assertIn("2 dokumenter i samme sak.", grouped[0].item.alert_details)
        self.assertEqual(separate, grouped[1])

    def test_incident_notifications_fire_once_and_recovery_requires_reported_outage(self):
        first = {"errors": {"x": "TimeoutError: one"}, "error_streaks": {"x": 1}}
        second = {"errors": {"x": "TimeoutError: two"}, "error_streaks": {"x": 2}}
        third = {"errors": {"x": "HTTPError: changed"}, "error_streaks": {"x": 3}}
        healthy = {"errors": {}, "error_streaks": {}}

        self.assertEqual((), reportable_failures({}, first))
        self.assertEqual(("x",), reportable_failures(first, second))
        self.assertEqual((), reportable_failures(second, third))
        self.assertEqual((), reportable_failures(second, second))
        self.assertEqual((), recovered_failures(first, healthy))
        self.assertEqual(("x",), recovered_failures(second, healthy))
        self.assertEqual(("x",), recovered_failures(third, healthy))

    def test_any_source_error_produces_nonzero_exit_code(self):
        healthy = RunResult(6, 0, 0, {})
        partial = RunResult(5, 0, 0, {"example-source": "SourceError"})
        self.assertEqual(0, result_exit_code(healthy))
        self.assertEqual(2, result_exit_code(partial))

    def test_doffin_production_hit_is_normalized_for_filtering(self):
        item = doffin_item("doffin", {
            "id": "2026-123456",
            "heading": "Synthetic procurement example",
            "description": "Alpha-rule procurement description",
            "buyer": [{"name": "Example Buyer"}],
            "publicationDate": "2026-08-20T09:00:00Z",
            "type": "COMPETITION",
            "status": "ACTIVE",
            "cpvCodes": ["00000000"],
            "doffinClassicUrl": "https://example.test/doffin/2026-123456",
        })
        self.assertIsNotNone(item)
        assert item is not None
        self.assertEqual("2026-123456", item.key)
        self.assertEqual("Synthetic procurement example", item.title)
        self.assertEqual("2026-08-20T09:00:00Z", item.published)
        self.assertEqual("https://example.test/doffin/2026-123456", item.url)
        self.assertIn("Example Buyer", item.searchable_text())
        self.assertIn("Alpha-rule", item.searchable_text())

    def test_euronext_listview_table_is_normalized(self):
        soup = BeautifulSoup(
            """
            <table>
              <thead><tr>
                <th>Tid</th><th>Selskap</th><th>Tittel</th><th>Sektor</th><th>Kategori</th>
              </tr></thead>
              <tbody>
                <tr><td colspan="5">14 Aug 2026</td></tr>
                <tr>
                  <td>07:00 CEST</td><td>EXAMPLE CORP</td>
                  <td><a href="/nb/products/equities/company-news/2026-1">Quarter report</a></td>
                  <td>Publishing</td><td>Half-year report</td>
                </tr>
              </tbody>
            </table>
            """,
            "html.parser",
        )
        items = _listview_items("euronext", soup, "https://example.test/listview/company-press-release/1")
        self.assertEqual(1, len(items))
        self.assertEqual("Quarter report", items[0].title)
        self.assertEqual("14 Aug 2026 07:00 CEST", items[0].published)
        self.assertEqual(
            "https://example.test/nb/products/equities/company-news/2026-1",
            items[0].url,
        )
        self.assertIn("EXAMPLE CORP", items[0].searchable_text())

    def test_new_source_types_are_registered(self):
        self.assertIn("doffin", SOURCE_TYPES)
        self.assertIn("hoyesterett", SOURCE_TYPES)

    def test_state_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(tmp)
            store.save("abc", {"seen": {"1": "x"}})
            self.assertEqual({"seen": {"1": "x"}}, store.load("abc"))

    def test_state_store_rejects_symbolic_link_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "target.json"
            target.write_text("{}", encoding="utf-8")
            (root / "abc.json").symlink_to(target)
            with self.assertRaisesRegex(ValueError, "symbolic link"):
                StateStore(root).load("abc")

    def test_runtime_safety_accepts_contract(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config").mkdir()
            (root / "state").mkdir()
            (root / "config" / "watchtower.toml").write_text(
                '[[source]]\nid="x"\nkind="regjeringen"\n[source.filter]\ninclude_any=["alpha-rule"]\n',
                encoding="utf-8",
            )
            self.assertEqual([], validate_runtime(root))

    def test_config_loads_private_rules(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "c.toml"
            p.write_text(
                '[[source]]\nid="r"\nkind="regjeringen"\nlabel="R"\n[source.filter]\ninclude_any=["bravo-rule"]\n',
                encoding="utf-8",
            )
            cfg = load_config(p)
            self.assertEqual("bravo-rule", cfg.sources[0].filters.include_any[0])
            self.assertEqual("smart", cfg.sources[0].filters.match_mode)

    def test_config_can_require_whole_word_matching(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "c.toml"
            p.write_text(
                '[[source]]\nid="r"\nkind="regjeringen"\n[source.filter]\nmatch_mode="whole_word"\ninclude_any=["alpha-rule"]\n',
                encoding="utf-8",
            )
            cfg = load_config(p)
            self.assertEqual("whole_word", cfg.sources[0].filters.match_mode)

    def test_slack_output_contains_source_and_link(self):
        old, _, _ = evaluate(self.source(), [self.item("Alpha-rule A")], None, max_seen=100)
        _, alerts, _ = evaluate(self.source(), [self.item("Alpha-rule B")], old, max_seen=100)
        text = format_slack(alerts)
        self.assertIn("WATCHTOWER", text)
        self.assertIn("https://example.test/1", text)


if __name__ == "__main__":
    unittest.main()
