"""Approved projects in explicit Forskningsrådet call result tables."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import json
import re
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup
from .changes import SnapshotSource, document, integer, public_url, strings
from .common import SourceError

HEADERS = ['Prosjektnr.', 'Organisasjon', 'Prosjekttittel', 'Tema', 'Søkt beløp', 'Publisert']
RESULTS_URL = 'https://www.forskningsradet.no/utlysninger/?timeframe=2'
FIFTH_COLUMNS = {'Søkt beløp': 'requested_amount', 'Tildelt beløp': 'awarded_amount',
                 'Gradsgivende institusjon': 'degree_institution'}


def _objects(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _objects(child)
    elif isinstance(value, list):
        for child in value:
            yield from _objects(child)


def _result_table(raw):
    soup = BeautifulSoup(raw, 'html.parser')
    result_blocks = []
    for script in soup.find_all('script'):
        text = script.get_text()
        if '"ProposalPage"' not in text:
            continue
        match = re.search(r'\bprops:\s*', text)
        if not match:
            raise SourceError('Forskningsrådet page payload is absent')
        try:
            props, _ = json.JSONDecoder().raw_decode(text[match.end():])
        except (ValueError, RecursionError) as exc:
            raise SourceError('Forskningsrådet page payload is invalid JSON') from exc
        result_blocks.extend(obj for obj in _objects(props) if obj.get('guid') == 'results')
    if len(result_blocks) != 1:
        raise SourceError('Forskningsrådet result block is absent or ambiguous')
    tables = [obj.get('table') for obj in _objects(result_blocks[0])
              if obj.get('title') == 'Innvilgede søknader' and 'table' in obj]
    if len(tables) != 1 or not isinstance(tables[0], dict):
        raise SourceError('Forskningsrådet approved table is absent, ambiguous or changed')
    header = tables[0].get('header')
    if (not isinstance(header, list) or len(header) != len(HEADERS)
            or [value.strip() if isinstance(value, str) else value for value in header[:4] + header[5:]]
            != HEADERS[:4] + HEADERS[5:]
            or not isinstance(header[4], str) or header[4].strip() not in FIFTH_COLUMNS):
        raise SourceError('Forskningsrådet approved table is absent, ambiguous or changed')
    rows = tables[0].get('rows')
    if not isinstance(rows, list):
        raise SourceError('Forskningsrådet result rows are invalid')
    return header[4].strip(), rows


def _year_outside_scope(url, years):
    if not isinstance(url, str):
        return False
    match = re.fullmatch(r"/utlysninger/(\d{4})/[^/]+/", urlparse(url).path)
    return bool(match and int(match.group(1)) not in years)


def _result_rows(raw):
    """Backward-compatible parser result for the established explicit-page contract."""
    return _result_table(raw)[1]


class ResearchAwardsSource(SnapshotSource):
    def __init__(self, config, *args, **kwargs):
        self.suppressed_call_urls = frozenset(strings(
            config.options.get('suppress_call_urls', []), 'suppress_call_urls', empty=True))
        for url in self.suppressed_call_urls:
            parsed = urlparse(public_url(url))
            if (parsed.hostname != 'www.forskningsradet.no' or parsed.query or parsed.fragment
                    or not re.fullmatch(r'/utlysninger/\d{4}/[^/]+/', parsed.path)):
                raise ValueError('suppress_call_urls requires exact official call URLs')
        # The rolling option extends a single configured starting year with
        # a stable scope; it must not quietly reset accepted record history
        # at the calendar transition. The explicit year remains the anchor.
        rolling = config.options.get('rolling_discovery_years', False)
        if not isinstance(rolling, bool):
            raise ValueError('rolling_discovery_years must be boolean')
        snapshot_config = replace(config, options={
            key: value for key, value in config.options.items()
            if key not in {'suppress_call_urls', 'rolling_discovery_years', 'max_retained_records'}})
        super().__init__(snapshot_config, *args, **kwargs)
        self.config = config
        self.discovery = config.options.get('discover_results', False)
        if not isinstance(self.discovery, bool):
            raise ValueError('discover_results must be boolean')
        self.urls = tuple(public_url(url) for url in config.urls)
        if (rolling or 'max_retained_records' in config.options) and not self.discovery:
            raise ValueError('rolling_discovery_years and max_retained_records require discovery mode')
        if self.discovery:
            if self.urls:
                raise ValueError('Discovery mode uses the fixed official result listing, not explicit urls')
            years = config.options.get('discovery_years')
            if (not isinstance(years, list) or not years or len(years) > 3
                    or any(type(year) is not int or not 2023 <= year <= datetime.now(timezone.utc).year for year in years)
                    or len(years) != len(set(years))):
                raise ValueError('discovery_years must contain 1-3 unique years from 2023 through the current year')
            if rolling:
                if len(years) != 1:
                    raise ValueError('rolling_discovery_years requires a single starting year')
                # Keep the current and preceding calendar year (not earlier
                # than the anchor); also allow already-published results for
                # the upcoming call year. Never fetch unmarked call pages.
                current_year = datetime.now(timezone.utc).year
                self.discovery_years = set(range(max(years[0], current_year - 1), current_year + 2))
            else:
                self.discovery_years = set(years)
            # Independent bounded history capacity; raising the retention
            # limit does not raise the per-poll page or row limit.
            self.max_retained_records = integer(config.options.get('max_retained_records', self.max_records),
                                                'max_retained_records', self.max_records, 10000)
            self.max_discovery_calls = integer(config.options.get('max_discovery_calls', 10),
                                               'max_discovery_calls', 1, 30)
            integer(config.options.get('max_listing_pages', 1), 'max_listing_pages', 1, 1)
            self.allow_empty = True
        elif not 1 <= len(self.urls) <= 10 or len(set(self.urls)) != len(self.urls):
            raise ValueError('urls must contain 1-10 distinct Forskningsrådet call pages')
        if any(urlparse(url).hostname != 'www.forskningsradet.no' or not urlparse(url).path.startswith('/utlysninger/') for url in self.urls):
            raise ValueError('urls must be official Forskningsrådet /utlysninger/ pages')
        if self.complete or 'removed' in self.events:
            raise ValueError('Call result pages cannot confirm removals')
        self._batch = None
        self._next_discovery = None
        self.field_labels = {'project_number': 'Prosjektnummer', 'organisation': 'Organisasjon',
            'project_title': 'Prosjekttittel', 'theme': 'Tema', 'requested_amount': 'Søkt beløp (kroner)',
            'awarded_amount': 'Tildelt beløp (kroner)', 'degree_institution': 'Gradsgivende institusjon',
            'outcome': 'Utfall', **self.field_labels}

    def fetch_with_state(self, previous):
        if not self.discovery:
            return super().fetch_with_state(previous)
        source_state = (previous or {}).get("source_state", {})
        stored = source_state.get("records", {})
        same_scope = stored.get("scope") == self.scope
        old_rows = stored.get("rows", {}) if same_scope else {}
        prior_batch = source_state.get("research_discovery") if same_scope else None
        if prior_batch is not None:
            if (not isinstance(prior_batch, dict) or prior_batch.get("scope") != self.scope
                    or not isinstance(prior_batch.get("queue"), list)
                    or not all(isinstance(url, str) for url in prior_batch["queue"])
                    or len(set(prior_batch["queue"])) != len(prior_batch["queue"])
                    or not isinstance(prior_batch.get("checked_at"), dict)
                    or not all(isinstance(url, str) and isinstance(stamp, str)
                               for url, stamp in prior_batch["checked_at"].items())
                    or not isinstance(prior_batch.get("baseline_pending"), list)
                    or not all(isinstance(url, str) for url in prior_batch["baseline_pending"])
                    or not set(prior_batch["baseline_pending"]) <= set(prior_batch["queue"])
                    or not set(prior_batch["checked_at"]) <= set(prior_batch["queue"])
                    or type(prior_batch.get("row_budget_deferred", False)) is not bool):
                raise SourceError("Invalid private research discovery progress")
        self._batch = {"prior": prior_batch, "baseline": not same_scope, "old_rows": old_rows}
        self._next_discovery = None
        self.coverage_warnings = []
        try:
            items = super().fetch_with_state(previous)
            # The listing is a discovery surface, not an authoritative
            # inventory of all historical awards. It can omit previously
            # listed pages; neither absence there nor absence in a table
            # confirms that an award was withdrawn. Preserve last accepted
            # rows (including pending confirmation progress) without emitting
            # them as fresh observations.
            listed = set(self._batch["listed_urls"])
            current = self._next["rows"]
            unlisted_pages = set()
            missing_rows = False
            for key, value in old_rows.items():
                if key in current:
                    continue
                url = value.get("row", {}).get("url")
                if _year_outside_scope(url, self.discovery_years):
                    # Deliberate expiry of an old calendar selection, not
                    # absence of a result within the active year window.
                    continue
                if url not in listed:
                    unlisted_pages.add(url)
                if url in self._batch["successful"]:
                    missing_rows = True
                current[key] = value
            if unlisted_pages or set(self._batch["all_urls"]) - listed:
                self.coverage_warnings.append("research_previous_pages_unlisted")
            if missing_rows:
                self.coverage_warnings.append("research_previous_rows_absent")
            if len(current) > self.max_retained_records:
                raise SourceError("Forskningsrådet retained results exceed max_retained_records")
            self._next_discovery = self._batch["next"]
            return items
        finally:
            self._batch = None

    def augment_state(self, state):
        state = super().augment_state(state)
        if self.discovery and self._next_discovery is not None:
            return {**state, "source_state": {**state["source_state"],
                    "research_discovery": self._next_discovery}}
        return state

    def _select_batch(self, urls):
        prior = self._batch["prior"] or {}
        listed = set(urls)
        # A result card may disappear from a valid but changing listing.
        # Retain official, previously discovered call URLs, even those not
        # yet visited in a baseline batch. Never follow foreign/stale URLs.
        previous_urls = list(dict.fromkeys([
            *prior.get("queue", []),
            *(value.get("row", {}).get("url")
              for value in self._batch["old_rows"].values()),
        ]))
        remembered = []
        for url in previous_urls:
            if not isinstance(url, str):
                raise SourceError("Invalid remembered result URL")
            parsed = urlparse(url)
            match = re.fullmatch(r"/utlysninger/(\d{4})/[^/]+/", parsed.path)
            if (parsed.scheme != "https" or parsed.hostname != "www.forskningsradet.no"
                    or parsed.netloc != "www.forskningsradet.no" or parsed.query
                    or parsed.fragment or not match):
                raise SourceError("Invalid remembered result URL")
            if int(match.group(1)) in self.discovery_years:
                remembered.append(url)
        urls = tuple(dict.fromkeys([*urls, *remembered]))
        # Bound queue growth even for pages containing no approved rows.
        if len(urls) > max(100, self.max_retained_records):
            raise SourceError("Forskningsrådet remembered calls exceed queue capacity")
        allowed = set(urls)
        queue = [url for url in prior.get("queue", []) if url in allowed]
        present = set(queue)
        new = [url for url in urls if url not in present]
        # Reserve at least half the budget for existing queued pages (one
        # page when the budget is one). Newly published results get some
        # priority, but continuous additions cannot starve existing pages.
        if queue:
            # A full row budget can prevent the nominal share of calls from
            # being consumed. Give the deferred queue first use of the next
            # batch; a stream of new cards must not displace earlier work.
            priority = 0 if prior.get("row_budget_deferred") else min(
                len(new), self.max_discovery_calls // 2)
            ordered = new[:priority] + queue + new[priority:]
        else:
            known_pages = {value.get("row", {}).get("url")
                           for value in self._batch["old_rows"].values()}
            ordered = [url for url in new if url not in known_pages]
            ordered.extend(url for url in new if url in known_pages)
        selected = ordered[:self.max_discovery_calls]
        checked = {url: stamp for url, stamp in prior.get("checked_at", {}).items()
                   if url in allowed}
        baseline_pending = set(urls) if self._batch["baseline"] else (
            set(prior.get("baseline_pending", [])) & allowed)
        if len(urls) > self.max_discovery_calls:
            # Even after a full rotation, no individual run is a fresh full
            # snapshot. Surface this limitation without discarding results.
            self.coverage_warnings.append("research_discovery_batched")
        self._batch.update({
            "all_urls": urls, "listed_urls": listed, "selected": selected, "ordered": ordered, "successful": set(),
            "baseline_pending": baseline_pending,
            "next": {"scope": self.scope,
                     "queue": ordered[self.max_discovery_calls:] + selected,
                     "checked_at": checked,
                     "baseline_pending": sorted(baseline_pending)},
        })
        return selected

    def _defer_for_rows(self, index):
        # Rotation advances only over pages whose attempt is complete. A page
        # deferred before row validation retains its previous state and
        # pending baseline; do not mark its rows observed or truncate it.
        ordered = self._batch["ordered"]
        progress = self._batch["next"]
        progress["queue"] = ordered[index:] + ordered[:index]
        progress["row_budget_deferred"] = True
        self.coverage_warnings.append("research_discovery_row_budget")

    def _item(self, row, event, details, suppress):
        initial_page = self._batch and row['url'] in self._batch.get("baseline_pending", ())
        return super()._item(row, event, details,
                             suppress or initial_page or row['url'] in self.suppressed_call_urls)

    def read_records(self):
        records = []
        urls = self._discovered_urls() if self.discovery else self.urls
        if self.discovery:
            if self._batch is not None:
                urls = self._select_batch(urls)
            elif len(urls) > self.max_discovery_calls:
                raise SourceError('Forskningsrådet selected result calls exceed max_discovery_calls')
        for index, url in enumerate(urls):
            if self._batch is not None and len(records) == self.max_records:
                self._defer_for_rows(index)
                break
            try:
                fifth_heading, result_rows = _result_table(document(self, url))
            except SourceError:
                # An unlisted page can be removed upstream. Preserve its
                # queue membership, last successful check and pending baseline
                # without allowing it to block every currently listed page.
                if self._batch is None or url in self._batch["listed_urls"]:
                    raise
                if "research_unlisted_pages_unavailable" not in self.coverage_warnings:
                    self.coverage_warnings.append("research_unlisted_pages_unavailable")
                continue
            if self._batch is not None:
                if len(result_rows) > self.max_records:
                    raise SourceError('Forskningsrådet results exceed max_records')
                if len(records) + len(result_rows) > self.max_records:
                    self._defer_for_rows(index)
                    break
            fifth_field = FIFTH_COLUMNS[fifth_heading]
            for cells in result_rows:
                if not isinstance(cells, list) or len(cells) != len(HEADERS) or any(not isinstance(cell, dict) for cell in cells):
                    raise SourceError('Forskningsrådet result row is incomplete')
                values = [cell.get('value') for cell in cells]
                if any(not isinstance(value, str) for value in values) or any(not values[i].strip() for i in (0, 1, 2, 4)):
                    raise SourceError('Forskningsrådet result row has invalid text fields')
                if not re.fullmatch(r'\d+', values[0].strip()):
                    raise SourceError('Forskningsrådet project number is invalid')
                fifth_value = values[4].strip()
                if fifth_field != 'degree_institution':
                    fifth_value = re.sub(r'\s+', '', fifth_value)
                    if not re.fullmatch(r'\d+(?:[.,]\d+)?', fifth_value):
                        raise SourceError('Forskningsrådet amount is invalid')
                published = cells[5].get('displayValue')
                try:
                    if not isinstance(published, str):
                        raise ValueError
                    published = datetime.strptime(published, '%d.%m.%Y').date().isoformat()
                except ValueError:
                    raise SourceError('Forskningsrådet publication date is invalid') from None
                project = values[0].strip()
                records.append({'key': f'{url}#{project}', 'title': values[2].strip(), 'url': url,
                    'published': published, 'fields': {'project_number': project,
                    'organisation': values[1].strip(), 'project_title': values[2].strip(),
                    'theme': values[3].strip(), fifth_field: fifth_value if fifth_field == 'degree_institution'
                    else fifth_value.replace(',', '.'),
                    'outcome': 'Innvilget søknad'}})
                if len(records) > self.max_records:
                    raise SourceError('Forskningsrådet results exceed max_records')
            if self._batch is not None:
                self._batch["successful"].add(url)
                progress = self._batch["next"]
                progress["checked_at"][url] = datetime.now(timezone.utc).isoformat(timespec="seconds")
                if url in progress["baseline_pending"]:
                    progress["baseline_pending"].remove(url)
        return records

    def _discovered_urls(self):
        soup = BeautifulSoup(document(self, RESULTS_URL), 'html.parser')
        # The official page declares a count per group and embeds hidden cards.
        # A partial/lazy-loaded page must fail before any project state is accepted.
        groups = soup.select('.proposal-group')
        if not groups or soup.select('[rel="next"], .pagination, [data-next-page]'):
            raise SourceError('Forskningsrådet result listing is absent or paginated')
        counted = 0
        for group in groups:
            header = group.select_one('.proposal-group--header')
            match = re.search(r'\((\d+) utlysning(?:er)?\)', header.get_text(' ', strip=True)) if header else None
            count = len(group.select('.proposal'))
            if not match or int(match.group(1)) != count:
                raise SourceError('Forskningsrådet declared group count does not match embedded calls')
            counted += count
        proposals = soup.select('.proposal')
        if counted != len(proposals):
            raise SourceError('Forskningsrådet calls are outside the counted groups')
        if not proposals:
            raise SourceError('Forskningsrådet result listing contains no proposal cards')
        urls, all_urls = [], set()
        for proposal in proposals:
            status = proposal.select_one('.status')
            link = proposal.select_one('a.proposal--link[href]')
            if status is None:
                raise SourceError('Forskningsrådet proposal card lacks status')
            text = status.get_text(' ', strip=True)
            marked = 'status--result-is-published' in status.get('class', [])
            if marked != (text == 'Se Resultat'):
                raise SourceError('Forskningsrådet result status marker changed')
            if not marked:
                continue
            if link is None:
                raise SourceError('Forskningsrådet result card lacks its call link')
            url = urljoin(RESULTS_URL, link['href']).split('#', 1)[0]
            parsed = urlparse(url)
            match = re.fullmatch(r'/utlysninger/(\d{4})/[^/]+/', parsed.path)
            if (parsed.scheme != 'https' or parsed.hostname != 'www.forskningsradet.no'
                    or parsed.query or not match):
                raise SourceError('Forskningsrådet result link is outside the supported original pages')
            if url in all_urls:
                raise SourceError('Forskningsrådet result listing repeated a call URL')
            all_urls.add(url)
            if int(match.group(1)) in self.discovery_years:
                urls.append(url)
        return tuple(urls)
