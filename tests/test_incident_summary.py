from __future__ import annotations

import unittest

from watchtower.incidents import summarize_sources


class IncidentSummaryTests(unittest.TestCase):
    def test_compacts_many_account_figures_but_keeps_other_sources(self):
        sources = [f"account_figures_{900000000 + number}_v1" for number in range(55)]
        sources += ["nrk_editorial_vacancies_v1", "storting_recent_vote_discovery"]
        summary = summarize_sources(sources)
        self.assertEqual(
            "BRREG-regnskapstall (55 kilder), nrk_editorial_vacancies_v1, storting_recent_vote_discovery",
            summary,
        )
        self.assertNotIn("account_figures_900000000", summary)

    def test_preserves_small_incidents_and_limits_unrelated_ids(self):
        self.assertEqual("ingen", summarize_sources([]))
        self.assertEqual("account_figures_a", summarize_sources(["account_figures_a"]))
        self.assertEqual("a, b", summarize_sources(["b", "a", "a"]))
        self.assertEqual("a, b + 2 andre", summarize_sources(["d", "c", "b", "a"], max_names=2))
        self.assertEqual(
            "account documents (4 kilder)",
            summarize_sources([f"account_documents_{900000000+i}_v2" for i in range(4)]),
        )
        self.assertEqual(
            "account_figures_a",
            summarize_sources(["account_figures_a"]),
        )



    def test_coverage_changes_are_reported_only_on_transition(self):
        from watchtower.incidents import coverage_transitions
        before = {"warnings": {"doffin": ["result_window_full"], "other": ["partial"]}}
        same = {"warnings": {"doffin": ["result_window_full"], "other": ["partial"]}}
        self.assertEqual(({}, {}), coverage_transitions(before, same))
        after = {"warnings": {"doffin": ["result_window_full", "no_overlap_with_previous_window"]}}
        self.assertEqual(
            ({"doffin": ("no_overlap_with_previous_window",)}, {"other": ("partial",)}),
            coverage_transitions(before, after),
        )

    def test_escalate_after_24_hours_only_once(self):
        from watchtower.incidents import reportable_escalations
        common = {
            "errors": {"account_figures_a": "SourceError: failed"},
            "error_since": {"account_figures_a": "2026-10-05T10:00:00+00:00"},
        }
        before = dict(common, last_run_at="2026-10-06T09:45:00+00:00",
                      error_streaks={"account_figures_a": 25})
        current = dict(common, last_run_at="2026-10-06T10:05:00+00:00",
                       error_streaks={"account_figures_a": 26})
        self.assertEqual(
            ("account_figures_a",),
            reportable_escalations(before, current, now="2026-10-06T10:05:00+00:00"),
        )
        self.assertEqual((), reportable_escalations(
            current, current, now="2026-10-06T11:05:00+00:00"))


    def test_actual_retry_crosses_age_threshold_after_idle_scheduler_ticks(self):
        from watchtower.incidents import reportable_escalations, reportable_failures
        common = {"errors": {"example": "SourceError: failed"},
                  "error_since": {"example": "2026-10-05T10:00:00+00:00"}}
        before = dict(common, last_run_at="2026-10-06T10:05:00+00:00",
                      error_last_failed_at={"example": "2026-10-06T09:45:00+00:00"},
                      error_streaks={"example": 25})
        current = dict(common, last_run_at="2026-10-06T10:45:00+00:00",
                       error_last_failed_at={"example": "2026-10-06T10:45:00+00:00"},
                       error_streaks={"example": 26})
        later = dict(common, last_run_at="2026-10-06T11:45:00+00:00",
                     error_last_failed_at={"example": "2026-10-06T11:45:00+00:00"},
                     error_streaks={"example": 27})
        self.assertEqual((), reportable_escalations(before, before, now=before["last_run_at"]))
        self.assertEqual(("example",), reportable_escalations(before, current, now=current["last_run_at"]))
        self.assertEqual((), reportable_escalations(current, later, now=later["last_run_at"]))
        self.assertEqual((), reportable_failures(current, current))

    def test_legacy_already_overdue_does_not_trigger_a_replay(self):
        from watchtower.incidents import reportable_escalations
        common = {"errors": {"example": "SourceError: failed"},
                  "error_since": {"example": "2026-10-05T10:00:00+00:00"}}
        before = dict(common, last_run_at="2026-10-07T10:05:00+00:00",
                      error_streaks={"example": 25})
        current = dict(common, last_run_at="2026-10-07T10:45:00+00:00",
                       error_last_failed_at={"example": "2026-10-07T10:45:00+00:00"},
                       error_streaks={"example": 26})
        self.assertEqual((), reportable_escalations(before, current, now=current["last_run_at"]))


    def test_embedded_failure_notifier_filters_only_confirmed_source_transitions(self):
        import json
        import os
        from pathlib import Path
        import subprocess
        import textwrap
        from unittest.mock import MagicMock, patch
        workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/monitor.yml").read_text()
        step = workflow.split("      - name: Report setup or monitor failure", 1)[1]
        script = compile(textwrap.dedent(step.split("python3 - <<'PY'\n", 1)[1].split("\n          PY", 1)[0]),
                         "failure-notifier", "exec")
        first = {"errors": {"example": "SourceError: failed"}, "error_streaks": {"example": 1}}
        second = dict(first, error_streaks={"example": 2})
        base = {"RUN_OUTCOME": "failure", "HEALTH_OUTCOME": "failure", "SOURCE_DEGRADED": "true",
                "SLACK_WEBHOOK_URL": "https://hooks.slack.com/services/synthetic"}
        healthy_summary = ("WATCHTOWER STATUS NEEDS ATTENTION; enabled_sources=2 healthy=1 late=0 "
                           "errors=1 not_started=0 coverage_limited=0 pending_batches=0 pending_delivery=0")
        for before, current, env, summary, send in (
            (first, second, {}, healthy_summary, True),
            (second, second, {}, healthy_summary, False),
            (second, second, {"SOURCE_DEGRADED": ""}, healthy_summary, True),
            (second, second, {"COMMIT_OUTCOME": "failure"}, healthy_summary, True),
            (second, second, {}, healthy_summary.replace("pending_delivery=0", "pending_delivery=1"), True),
            (second, second, {}, "invalid health output", True),
        ):
            with self.subTest(env=env, summary=summary, sent=send):
                def read(path, **kw):
                    if path.name == "_status.json":
                        return json.dumps(current)
                    if path.name == "watchtower-status-before.json":
                        return json.dumps(before)
                    return '[notifications]\nprovider = "slack"\n'
                response = MagicMock()
                response.__enter__.return_value.status = 200
                with patch.dict(os.environ, {**base, **env}, clear=True), \
                     patch.object(Path, "read_text", read), patch.object(Path, "exists", return_value=True), \
                     patch("subprocess.run", return_value=subprocess.CompletedProcess([], 2, summary, "")), \
                     patch("urllib.request.urlopen", return_value=response) as post:
                    if send:
                        exec(script, {})
                    else:
                        with self.assertRaises(SystemExit) as exit_info:
                            exec(script, {})
                        self.assertEqual(0, exit_info.exception.code)
                    self.assertEqual(int(send), post.call_count)


if __name__ == "__main__":
    unittest.main()
