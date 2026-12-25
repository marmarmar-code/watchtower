from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
import xml.etree.ElementTree as ET
from unittest.mock import Mock

import requests

from watchtower.config import FilterRule, SourceConfig
from watchtower.diagnostics import failure_detail
from watchtower.engine import evaluate, _safe_error
from watchtower.models import Item
from watchtower.sources.common import Source, SourceError, HttpRequestBudget
from watchtower.sources.stortinget import _stable_text


class StubSource(Source):
    def fetch(self) -> list[Item]:
        return []


def response(status: int, *, retry_after: str | None = None) -> requests.Response:
    value = requests.Response()
    value.status_code = status
    value._content = b"ok"
    value.raw = Mock()
    value.url = "https://example.test/source"
    if retry_after is not None:
        value.headers["Retry-After"] = retry_after
    return value


class ResilienceTests(unittest.TestCase):
    def source_config(self) -> SourceConfig:
        return SourceConfig(
            id="example-source",
            kind="regjeringen",
            filters=FilterRule(include_any=("alpha",)),
        )

    def test_transient_http_failure_is_retried(self):
        delays: list[float] = []
        source = StubSource(
            self.source_config(),
            retry_attempts=3,
            sleep=delays.append,
        )
        source.session.get = Mock(side_effect=[response(500), response(200)])

        result = source.get("https://example.test/source")

        self.assertEqual(200, result.status_code)
        self.assertEqual(2, source.session.get.call_count)
        self.assertEqual([1.0], delays)

    def test_transport_errors_use_bounded_diagnostic_without_sensitive_details(self):
        for cls, label in (
            (requests.exceptions.ConnectTimeout, "connect timeout"),
            (requests.exceptions.ReadTimeout, "read timeout"),
            (requests.exceptions.SSLError, "TLS failure"),
            (requests.exceptions.ProxyError, "proxy failure"),
            (requests.exceptions.ConnectionError, "connection failure"),
            (requests.exceptions.ChunkedEncodingError, "incomplete response"),
            (requests.exceptions.ContentDecodingError, "response decoding failure"),
            (requests.exceptions.TooManyRedirects, "redirect limit"),
            (requests.exceptions.RequestException, "request failure"),
        ):
            with self.subTest(error=cls.__name__):
                exc = cls("https://example.test/source?credential=synthetic-secret")
                delays = []
                source = StubSource(self.source_config(), retry_attempts=2, sleep=delays.append)
                source.session.get = Mock(side_effect=exc)
                with self.assertRaises(SourceError) as cm:
                    source.get("https://example.test/source")
                self.assertEqual(f"request failed for example-source ({label})", str(cm.exception))
                self.assertEqual(f"RequestException: {label}", _safe_error(exc))
                self.assertEqual(2, source.session.get.call_count)
                self.assertEqual([1.0], delays)

    def test_rate_limit_ends_request_and_preserves_deadline(self):
        for method, header in [
            ("get", "3600"),
            ("post", format_datetime(datetime.now(timezone.utc) + timedelta(hours=1), usegmt=True)),
            ("get", None),
        ]:
            with self.subTest(method=method, header=header):
                delays = []
                source = StubSource(self.source_config(), retry_attempts=3, sleep=delays.append)
                reply = response(429, retry_after=header)
                call = Mock(return_value=reply)
                setattr(source.session, method, call)
                before = datetime.now(timezone.utc)
                with self.assertRaisesRegex(SourceError, "HTTP 429") as cm:
                    getattr(source, method)("https://example.test/source")
                self.assertEqual(1, call.call_count)
                self.assertEqual([], delays)
                if header:
                    self.assertGreater(cm.exception.retry_not_before, before + timedelta(minutes=59))
                else:
                    self.assertGreater(cm.exception.retry_not_before, before + timedelta(minutes=4))

    def test_long_service_retry_after_defers_without_sleep(self):
        delays = []
        source = StubSource(self.source_config(), retry_attempts=3, sleep=delays.append)
        source.session.get = Mock(return_value=response(503, retry_after="120"))
        with self.assertRaises(SourceError) as cm:
            source.get("https://example.test/source")
        self.assertIsNotNone(cm.exception.retry_not_before)
        self.assertEqual(1, source.session.get.call_count)
        self.assertEqual([], delays)

    def test_shared_stortinget_rate_budget_limits_rolling_window(self):
        ticks = [0.0]
        delays = []
        def sleep(delay):
            delays.append(delay)
            ticks[0] += delay
        budget = HttpRequestBudget(clock=lambda: ticks[0], sleep=sleep)
        urls = ["https://data.stortinget.no/eksport/saker", "https://data.stortinget.no/eksport/voteringer"]
        one, two = StubSource(self.source_config()), StubSource(self.source_config())
        one.request_budget = two.request_budget = budget
        one.session.get = Mock(return_value=response(200))
        two.session.get = Mock(return_value=response(200))
        for _ in range(40):
            one.get(urls[0])
            two.get(urls[1])
        self.assertEqual([], delays)
        two.get("https://example.test/source")
        self.assertEqual([], delays)
        one.get(urls[0])
        self.assertAlmostEqual(60.01, delays[0])
        self.assertEqual(1, len(delays))

    def test_shared_budget_blocks_other_requests_to_rate_limited_host(self):
        budget = HttpRequestBudget()
        one, two = StubSource(self.source_config()), StubSource(self.source_config())
        one.request_budget = two.request_budget = budget
        one.session.get = Mock(return_value=response(429))
        two.session.get = Mock(return_value=response(200))
        with self.assertRaises(SourceError):
            one.get("https://example.test/one")
        with self.assertRaises(SourceError):
            two.get("https://example.test/two")
        self.assertEqual(0, two.session.get.call_count)
        two.get("https://other.test/two")
        self.assertEqual(1, two.session.get.call_count)

    def test_permanent_http_failure_is_not_retried(self):
        delays: list[float] = []
        source = StubSource(
            self.source_config(),
            retry_attempts=3,
            sleep=delays.append,
        )
        source.session.get = Mock(return_value=response(404))

        with self.assertRaisesRegex(SourceError, "HTTP 404"):
            source.get("https://example.test/source")

        self.assertEqual(1, source.session.get.call_count)
        self.assertEqual([], delays)

    def test_read_only_post_search_retries_transient_failure(self):
        delays: list[float] = []
        source = StubSource(
            self.source_config(),
            retry_attempts=2,
            sleep=delays.append,
        )
        source.session.post = Mock(side_effect=[response(503), response(200)])

        result = source.post("https://example.test/search", json=[{"field": "x"}])

        self.assertEqual(200, result.status_code)
        self.assertEqual(2, source.session.post.call_count)
        self.assertEqual([1.0], delays)

    def test_shuffled_unchanged_items_do_not_rewrite_state(self):
        config = self.source_config()
        first = Item("example-source", "1", "Alpha one", "https://example.test/1")
        second = Item("example-source", "2", "Alpha two", "https://example.test/2")
        previous, _, _ = evaluate(config, [first, second], None, max_seen=100)

        current, alerts, baseline = evaluate(config, [second, first], previous, max_seen=100)

        self.assertFalse(baseline)
        self.assertEqual([], alerts)
        self.assertEqual(previous, current)

    def test_stortinget_text_is_stable_when_nested_xml_order_changes(self):
        first = ET.fromstring(
            """
            <sporsmal>
              <id>123</id>
              <tittel>Alpha question</tittel>
              <emne_liste><emne><navn>Synthetic Topic One</navn></emne><emne><navn>Synthetic Topic Two</navn></emne></emne_liste>
            </sporsmal>
            """
        )
        shuffled = ET.fromstring(
            """
            <sporsmal>
              <emne_liste><emne><navn>Synthetic Topic Two</navn></emne><emne><navn>Synthetic Topic One</navn></emne></emne_liste>
              <tittel>Alpha question</tittel>
              <id>123</id>
            </sporsmal>
            """
        )

        self.assertEqual(_stable_text(first), _stable_text(shuffled))
        self.assertIn("Alpha question", _stable_text(first))

    def test_real_content_update_moves_item_to_recent_end(self):
        config = self.source_config()
        first = Item("example-source", "1", "Alpha one", "https://example.test/1")
        second = Item("example-source", "2", "Alpha two", "https://example.test/2")
        previous, _, _ = evaluate(config, [first, second], None, max_seen=100)
        updated_first = Item(
            "example-source",
            "1",
            "Alpha one updated",
            "https://example.test/1",
        )

        current, alerts, _ = evaluate(config, [second, updated_first], previous, max_seen=100)

        self.assertEqual(["2", "1"], current["order"])
        self.assertEqual(1, len(alerts))
        self.assertEqual("updated", alerts[0].change)

    def test_failure_detail_exposes_source_and_status_only(self):
        detail = failure_detail(
            {
                "errors": {
                    "euronext": "SourceError: euronext returned HTTP 500",
                    "other": "ParserError: private and unnecessary detail",
                }
            }
        )

        self.assertEqual("euronext (HTTP 500), other (ParserError)", detail)
        self.assertNotIn("private", detail)


if __name__ == "__main__":
    unittest.main()
