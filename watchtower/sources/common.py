from __future__ import annotations

from abc import ABC, abstractmethod
from collections import deque
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urlsplit
import time

import requests

from ..config import SourceConfig
from ..models import Item


_TRANSIENT_STATUS_CODES = {408, 425, 429}


class SourceError(RuntimeError):
    def __init__(self, message: str, *, retry_not_before: datetime | None = None):
        super().__init__(message)
        self.retry_not_before = retry_not_before


def request_failure_kind(exc: requests.RequestException) -> str:
    """Classify a transport failure without persisting exception text or URLs."""
    kinds = (
        (requests.exceptions.ConnectTimeout, "connect timeout"),
        (requests.exceptions.ReadTimeout, "read timeout"),
        (requests.exceptions.Timeout, "timeout"),
        (requests.exceptions.SSLError, "TLS failure"),
        (requests.exceptions.ProxyError, "proxy failure"),
        (requests.exceptions.ConnectionError, "connection failure"),
        (requests.exceptions.ChunkedEncodingError, "incomplete response"),
        (requests.exceptions.ContentDecodingError, "response decoding failure"),
        (requests.exceptions.TooManyRedirects, "redirect limit"),
        (requests.exceptions.InvalidURL, "invalid request URL"),
    )
    return next((kind for cls, kind in kinds if isinstance(exc, cls)), "request failure")


def _is_retryable_status(status_code: int) -> bool:
    return status_code in _TRANSIENT_STATUS_CODES or 500 <= status_code < 600


def _retry_deadline(response: requests.Response, now: datetime) -> datetime | None:
    """Interpret RFC Retry-After without shortening the server's deadline."""
    raw = response.headers.get("Retry-After", "").strip()
    if not raw:
        return None
    try:
        if raw.isascii() and raw.isdecimal():
            return now + timedelta(seconds=int(raw))
        parsed = parsedate_to_datetime(raw)
        if parsed.tzinfo is None:
            return None
        return max(now, parsed.astimezone(timezone.utc))
    except (OverflowError, ValueError, TypeError, AttributeError):
        return None


def _retry_delay(attempt: int) -> float:
    return float(min(attempt, 5))


class HttpRequestBudget:
    """Share a conservative request budget across sources in a single run.

    Stortinget documents a maximum of 100 requests/minute. Use 80 to leave
    headroom for redirects or other clients; no new calls are introduced.
    https://data.stortinget.no/om-datatjenesten/bruksvilkar/
    """
    def __init__(self, *, clock=time.monotonic, sleep=time.sleep):
        self.clock = clock
        self.sleep = sleep
        self.stamps = deque()
        self.blocked = {}

    def before_request(self, url):
        host = urlsplit(url).hostname
        deadline = self.blocked.get(host)
        if deadline and datetime.now(timezone.utc) < deadline:
            raise SourceError("provider requested retry delay", retry_not_before=deadline)
        if host != "data.stortinget.no":
            return
        # Rolling window, not a wall-clock minute bucket. The tiny margin
        # prevents boundary races when the provider counts inclusively.
        while self.stamps and self.clock() - self.stamps[0] >= 60.01:
            self.stamps.popleft()
        while len(self.stamps) >= 80:
            self.sleep(max(0.01, 60.01 - (self.clock() - self.stamps[0])))
            while self.stamps and self.clock() - self.stamps[0] >= 60.01:
                self.stamps.popleft()
        self.stamps.append(self.clock())

    def defer(self, url, deadline):
        host = urlsplit(url).hostname
        if host:
            self.blocked[host] = max(deadline, self.blocked.get(host, deadline))


class Source(ABC):
    def __init__(
        self,
        config: SourceConfig,
        timeout: float = 30.0,
        *,
        retry_attempts: int = 3,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.config = config
        self.coverage_warnings: list[str] = []
        self.timeout = timeout
        self.retry_attempts = max(1, int(retry_attempts))
        self.sleep = sleep
        self.request_budget = HttpRequestBudget()
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": "watchtower/0.6 (+public-source-monitor)"})

    def get(
        self,
        url: str,
        *,
        accepted_statuses: tuple[int, ...] = (),
        **kwargs,
    ) -> requests.Response:
        return self._request(self.session.get, url, accepted_statuses, **kwargs)

    def post(
        self,
        url: str,
        *,
        accepted_statuses: tuple[int, ...] = (),
        **kwargs,
    ) -> requests.Response:
        """Perform a retry-safe POST used only by read-only public searches."""
        return self._request(self.session.post, url, accepted_statuses, **kwargs)

    def _request(self, request, url, accepted_statuses, **kwargs):
        for attempt in range(1, self.retry_attempts + 1):
            self.request_budget.before_request(url)
            try:
                response = request(url, timeout=self.timeout, **kwargs)
            except requests.RequestException as exc:
                if attempt >= self.retry_attempts:
                    raise SourceError(f"request failed for {self.config.id} ({request_failure_kind(exc)})") from exc
                self.sleep(_retry_delay(attempt))
                continue

            if response.status_code == 200 or response.status_code in accepted_statuses:
                return response

            status = response.status_code
            now = datetime.now(timezone.utc)
            deadline = _retry_deadline(response, now) if _is_retryable_status(status) else None
            delay = max(0.0, (deadline - now).total_seconds()) if deadline else _retry_delay(attempt)
            response.close()
            # A 429 is a request to slow down, not an invitation to retry in
            # the same polling cycle. Do not sleep on a runner for long waits;
            # preserve the actual deadline for the scheduler instead.
            if (status == 429 or not _is_retryable_status(status)
                    or attempt >= self.retry_attempts or delay > 30):
                if status == 429:
                    deadline = max(deadline or now, now + timedelta(minutes=5))
                    self.request_budget.defer(url, deadline)
                raise SourceError(f"{self.config.id} returned HTTP {status}",
                                  retry_not_before=deadline)
            self.sleep(delay)

        raise SourceError(f"request failed for {self.config.id}")

    def fetch_with_state(self, previous: dict[str, Any] | None) -> list[Item]:
        return self.fetch()

    def augment_state(self, state: dict[str, Any]) -> dict[str, Any]:
        """Add source-specific private state after generic item evaluation."""
        return state

    @abstractmethod
    def fetch(self) -> list[Item]:
        raise NotImplementedError
