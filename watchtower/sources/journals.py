"""Bounded public eInnsyn journalpost search."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
import re
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit, urlunsplit

from .changes import SnapshotSource, document, integer, public_url, strings
from .common import SourceError

DEFAULT_URL = "https://api.einnsyn.no/search"
PUBLIC_SEARCH_URL = "https://einnsyn.no/search"
_ID = re.compile(r"^jp_[0-9a-hjkmnp-tv-z]{26}$")
_ENHET_ID = re.compile(r"^enh_[0-9a-hjkmnp-tv-z]{26}$")
_REFERENCE = re.compile(r"^[a-z]+_[0-9a-hjkmnp-tv-z]{26}$")


class JournalsSource(SnapshotSource):
    """Monitor a complete bounded eInnsyn result window; never infer outcomes."""

    def __init__(self, config, *args, **kwargs):
        super().__init__(config, *args, **kwargs)
        if config.urls and config.urls != (DEFAULT_URL,):
            raise ValueError("journals uses the official eInnsyn search API")
        if self.complete or "removed" in self.events:
            raise ValueError("eInnsyn search cannot confirm removals")
        self.url = DEFAULT_URL
        self.max_pages = integer(config.options.get("max_pages", 10), "max_pages", 1, 20)
        self.limit = min(self.max_records, integer(config.options.get("limit", 100), "limit", 1, 100))
        self.query = _optional_text(config.options.get("query"))
        self.part = _optional_text(config.options.get("korrespondansepart_navn"))
        self.title = _optional_text(config.options.get("tittel"))
        self.unit = _optional_text(config.options.get("administrativ_enhet"))
        self.include_case_title = config.options.get("include_case_title", False)
        if not isinstance(self.include_case_title, bool):
            raise ValueError("include_case_title must be boolean")
        if self.include_case_title:
            self.field_labels = {"sakstittel": "Offentlig sakstittel", **self.field_labels}
        if "administrativ_enhet" in config.options and not _ENHET_ID.fullmatch(self.unit):
            raise ValueError("administrativ_enhet must be an official eInnsyn Enhet ID")
        self.title_queries = strings(config.options.get("title_queries", []), "title_queries", empty=True)
        if self.title and self.title_queries:
            raise ValueError("journals accepts tittel or title_queries, not both")
        if len(self.title_queries) > 60:
            raise ValueError("journals title_queries is limited to 60 searches")
        self.lookback_days = integer(config.options.get("lookback_days", 14), "lookback_days", 1, 366)
        if not any((self.query, self.part, self.title, self.title_queries, self.unit)):
            raise ValueError("journals requires an explicit query, party, title or unit")

    def read_records(self):
        today = datetime.now(timezone.utc).date()
        records = {}
        for title in self.title_queries or (self.title,):
            for row in self._read_query(self._params(today, title)):
                if row["key"] in records and records[row["key"]] != row:
                    raise SourceError("eInnsyn returned conflicting journalpost records")
                records[row["key"]] = row
                if len(records) > self.max_records:
                    raise SourceError("eInnsyn exceeded max_records; narrow the query")
        return list(records.values())

    def _read_query(self, fixed):
        url, seen_urls, rows = self.url, set(), []
        for _ in range(self.max_pages):
            page_url = _with_params(url, fixed)
            if page_url in seen_urls:
                raise SourceError("eInnsyn pagination loop")
            seen_urls.add(page_url)
            payload = _json(document(self, page_url))
            # The API returns an optional summary alongside its result window.
            # It is not used for cursor pagination.
            if set(payload) - {"items", "next", "previous", "total"}:
                raise SourceError("eInnsyn response schema changed")
            if "total" in payload and not isinstance(payload["total"], dict):
                raise SourceError("eInnsyn total summary is invalid")
            items = payload.get("items")
            if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
                raise SourceError("eInnsyn response lacks a valid items array")
            # The unit filter is deliberately exact: a response containing
            # a different or absent publishing unit is not a validated result.
            if self.unit and any(item.get("administrativEnhetObjekt") != self.unit for item in items):
                raise SourceError("eInnsyn result is outside the configured publishing unit")
            rows.extend(_record(item, include_case_title=self.include_case_title) for item in items)
            if len(rows) > self.max_records:
                raise SourceError("eInnsyn exceeded max_records; narrow the query")
            next_url = payload.get("next")
            if next_url is None:
                return rows
            url = _next_url(next_url)
        raise SourceError("eInnsyn pagination exceeded max_pages")

    def _params(self, today: date, title: str | None = None):
        params = {
            "entity": "Journalpost", "limit": self.limit,
            "sortBy": "publisertDato", "sortOrder": "desc",
            "publisertDatoFrom": (today - timedelta(days=self.lookback_days)).isoformat(),
            "publisertDatoTo": today.isoformat(),
        }
        if self.include_case_title:
            params["expand"] = "saksmappe"
        for key, value in (("query", self.query), ("korrespondansepartNavn", self.part), ("tittel", self.title if title is None else title), ("administrativEnhet", self.unit)):
            if value:
                params[key] = value
        return params

    def describe_change(self, name, before, after):
        labels = {"offentligTittel": "Offentlig tittel", "journalposttype": "Journalposttype", "journaldato": "Journaldato", "sakstittel": "Offentlig sakstittel"}
        return f"{labels[name]}: {before or 'ikke oppgitt'} → {after or 'ikke oppgitt'}"


def _record(row, *, include_case_title=False):
    identity = row.get("id")
    if not isinstance(identity, str) or not _ID.fullmatch(identity):
        raise SourceError("eInnsyn item lacks a valid journalpost id")
    if row.get("entity") not in (None, "Journalpost"):
        raise SourceError("eInnsyn search returned another entity type")
    title = row.get("offentligTittel")
    if not isinstance(title, str) or not title.strip():
        raise SourceError("eInnsyn journalpost lacks offentligTittel")
    published = _timestamp(row.get("publisertDato"), "publisertDato")
    journal_date = row.get("journaldato")
    if journal_date is not None:
        try:
            if not isinstance(journal_date, str):
                raise ValueError
            date.fromisoformat(journal_date)
        except ValueError:
            raise SourceError("eInnsyn journaldato is invalid") from None
    post_type = row.get("journalposttype")
    if post_type is not None and (not isinstance(post_type, str) or not post_type.strip()):
        raise SourceError("eInnsyn journalposttype is invalid")
    case = row.get("saksmappe")
    case_title = None
    if include_case_title and case is not None:
        if (not isinstance(case, dict) or case.get("entity") != "Saksmappe"
                or not isinstance(case.get("id"), str) or not re.fullmatch(r"sm_[0-9a-hjkmnp-tv-z]{26}", case["id"])
                or not isinstance(case.get("offentligTittel"), str) or not case["offentligTittel"].strip()):
            raise SourceError("eInnsyn expanded case lacks public title or identity")
        case_title = case["offentligTittel"].strip()
        case = case["id"]
    for name in ("saksmappe", "administrativEnhetObjekt"):
        value = case if name == "saksmappe" else row.get(name)
        if value is not None and (not isinstance(value, str) or not _REFERENCE.fullmatch(value)):
            raise SourceError(f"eInnsyn {name} reference is invalid")
    parties = row.get("korrespondansepart")
    if parties is not None and (not isinstance(parties, list) or any(not isinstance(value, str) or not _REFERENCE.fullmatch(value) for value in parties)):
        raise SourceError("eInnsyn korrespondansepart references are invalid")
    fields = {"offentligTittel": title.strip(), "journalposttype": post_type, "journaldato": journal_date}
    metadata = {}
    if include_case_title:
        fields["sakstittel"] = case_title
    if isinstance(case, str) and case:
        metadata["group_key"] = "journal-case:" + case
    return {"key": identity, "title": title.strip(),
            "url": _public_journalpost_url(title),
            "published": published, "fields": fields, "metadata": metadata}


def _public_journalpost_url(title):
    # eInnsyn's current public frontend has no implemented journalpost detail
    # page. Link to its supported journalpost search instead of inventing a
    # /journalpost/{id} route that returns an error.
    return PUBLIC_SEARCH_URL + "?" + urlencode({
        "q": title.strip(),
        "entity": "Journalpost",
    })


def _timestamp(value, name):
    try:
        if not isinstance(value, str):
            raise ValueError
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise ValueError
    except ValueError:
        raise SourceError(f"eInnsyn {name} is invalid") from None
    return value


def _json(data):
    try:
        value = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SourceError("eInnsyn response was not valid JSON") from exc
    if not isinstance(value, dict):
        raise SourceError("eInnsyn response was not an object")
    return value


def _next_url(value):
    if not isinstance(value, str) or not value:
        raise SourceError("eInnsyn next URL is invalid")
    url = urljoin(DEFAULT_URL, value)
    parts = urlsplit(url)
    cursors = parse_qs(parts.query).get("startingAfter", [])
    if (parts.scheme, parts.netloc, parts.path, parts.fragment) != ("https", "api.einnsyn.no", "/search", "") or len(cursors) != 2:
        raise SourceError("eInnsyn next URL left the search cursor scope")
    public_url(url)
    return url


def _with_params(url, params):
    parts = urlsplit(url)
    query = parse_qs(parts.query, keep_blank_values=True)
    query.update({key: [str(value)] for key, value in params.items()})
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query, doseq=True), ""))


def _optional_text(value):
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("journal filter values must be strings")
    return value.strip()
