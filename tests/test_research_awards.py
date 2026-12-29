import json
import unittest
from unittest.mock import Mock
from watchtower.config import FilterRule, SourceConfig
from watchtower.sources.common import SourceError
from watchtower.sources.research_awards import ResearchAwardsSource, HEADERS


def html(title='Innvilgede søknader', values=None, header=None, published='15.06.2026'):
    values = values or ['363504', 'Institutt', 'Prosjekt', 'Tema', '20000000', '639170784000000000']
    cells = [{'value': value} for value in values]
    cells[-1]['displayValue'] = published
    props = {'sections': [{'guid': 'results', 'content': {'tables': [
        {'title': title, 'table': {'header': header or HEADERS, 'rows': [cells]}}
    ]}}]}
    return ('<script>window.__REACT_COMPONENTS__.push({name: "ProposalPage", props: '
            + json.dumps(props) + '});</script>').encode()


def source(raw):
    config = SourceConfig(id='rcn', kind='research_awards', label='RCN',
        urls=('https://www.forskningsradet.no/utlysninger/2025/example/',),
        filters=FilterRule(match_all=True), options={})
    source = ResearchAwardsSource(config)
    source.get = Mock(return_value=Mock(status_code=200, headers={}, iter_content=Mock(return_value=[raw])))
    return source


def listing(cards):
    return (f'<form class="proposal-list-page"><div class="proposal-group"><div class="proposal-group--header">Type ({len(cards)} utlysninger)</div>' + ''.join(
        f'<div class="proposal"><div class="status {css}">{status}</div>'
        f'<a class="proposal--link" href="{url}">Call</a></div>'
        for status, url, css in cards) + '</div></form>').encode()


def discovery(list_raw, result_pages, **options):
    config = SourceConfig(id='rcn', kind='research_awards', label='RCN', urls=(),
        filters=FilterRule(match_all=True), options={'discover_results': True,
        'discovery_years': [2026], 'max_discovery_calls': 3, **options})
    source = ResearchAwardsSource(config)
    replies = [list_raw, *result_pages]
    source.get = Mock(side_effect=[Mock(status_code=200, headers={},
        iter_content=Mock(return_value=[raw]), close=Mock()) for raw in replies])
    return source


class ResearchAwardsTests(unittest.TestCase):
    def test_requested_amount_and_source_outcome(self):
        row = source(html()).read_records()[0]
        self.assertEqual('20000000', row['fields']['requested_amount'])
        self.assertEqual('Innvilget søknad', row['fields']['outcome'])
        self.assertEqual('2026-06-15', row['published'])
        self.assertNotIn('awarded_amount', row['fields'])
        self.assertNotIn('published', row['fields'])

    def test_source_amount_grouping_spaces_are_normalized(self):
        row = source(html(values=['363504', 'Institutt', 'Prosjekt', 'Tema', '20 000 000', 'date'])).read_records()[0]
        self.assertEqual('20000000', row['fields']['requested_amount'])

    def test_rejects_wrong_heading_schema_types_and_date(self):
        for raw in (html(title='Avslåtte søknader'), html(header=['Wrong']),
                    html(published='31.02.2026'), html(values=['363504', None, 'Title', '', '200', 'date']),
                    html(values=['363504', 'Org', 'Title', '', 'NaN', 'date'])):
            with self.subTest(raw=raw), self.assertRaises(SourceError):
                source(raw).read_records()

    def test_duplicate_result_block_is_not_silently_selected(self):
        with self.assertRaises(SourceError):
            source(html() + html()).read_records()

    def test_requires_official_url(self):
        config = SourceConfig(id='rcn', kind='research_awards', label='RCN',
            urls=('https://example.com/utlysninger/example/',), filters=FilterRule(match_all=True), options={})
        with self.assertRaises(ValueError):
            ResearchAwardsSource(config)

    def test_opt_in_discovery_reads_every_selected_result_call(self):
        cards = [('Se Resultat', '/utlysninger/2026/first/#results', 'status--result-is-published'),
                 ('Gjennomført', '/utlysninger/2026/not-ready/', 'status--is-completed'),
                 ('Se Resultat', '/utlysninger/2025/older/#results', 'status--result-is-published'),
                 ('Se Resultat', '/utlysninger/2026/second/#results', 'status--result-is-published')]
        second = html(values=['363505', 'Institutt 2', 'Prosjekt 2', 'Tema', '300000', 'date'])
        source = discovery(listing(cards), [html(), second])
        rows = source.read_records()
        self.assertEqual(['363504', '363505'], [row['fields']['project_number'] for row in rows])
        self.assertEqual(3, source.get.call_count)
        self.assertTrue(all('/2026/' in row['url'] for row in rows))

    def test_discovery_supports_observed_result_table_variants(self):
        cards = [('Se Resultat', '/utlysninger/2026/phd/#results', 'status--result-is-published'),
                 ('Se Resultat', '/utlysninger/2026/award/#results', 'status--result-is-published')]
        phd_header = HEADERS[:4] + [' Gradsgivende institusjon '] + HEADERS[5:]
        phd = html(header=phd_header, values=['363504', 'Org', 'Ph.d.', '', 'Universitetet', 'date'])
        award_header = HEADERS[:4] + ['Tildelt beløp'] + HEADERS[5:]
        award = html(header=award_header, values=['363505', 'Org', 'Award', '', '1500000', 'date'])
        rows = discovery(listing(cards), [phd, award]).read_records()
        self.assertEqual('Universitetet', rows[0]['fields']['degree_institution'])
        self.assertEqual('1500000', rows[1]['fields']['awarded_amount'])

    def test_discovery_rejects_truncation_duplicates_and_bad_cards(self):
        card = ('Se Resultat', '/utlysninger/2026/first/#results', 'status--result-is-published')
        for raw, options in ((listing([card, card]), {}),
                             (listing([card, ('Se Resultat', '/utlysninger/2026/second/', 'x')]),
                              {'max_discovery_calls': 1}),
                             (listing([('Se Resultat', 'https://example.test/utlysninger/2026/x/', 'x')]), {}),
                             (b'<div class="proposal"><a class="proposal--link" href="/utlysninger/2026/x/">X</a></div>', {}),
                             (b'<html>maintenance</html>', {})):
            with self.subTest(raw=raw), self.assertRaises(SourceError):
                discovery(raw, [], **options).read_records()

    def test_discovery_empty_selected_year_is_valid_and_configuration_is_strict(self):
        cards = [('Se Resultat', '/utlysninger/2025/older/#results', 'status--result-is-published')]
        self.assertEqual([], discovery(listing(cards), []).read_records())
        invalid = [
            {'discover_results': 'yes', 'discovery_years': [2026]},
            {'discover_results': True, 'discovery_years': [True]},
            {'discover_results': True, 'discovery_years': [2026], 'max_discovery_calls': '3'},
            {'discover_results': True, 'discovery_years': [2026], 'max_listing_pages': 2},
            {'discover_results': True, 'discovery_years': [2026], 'max_listing_pages': True},
        ]
        for options in invalid:
            config = SourceConfig(id='rcn', kind='research_awards', label='RCN', urls=(),
                filters=FilterRule(match_all=True), options=options)
            with self.assertRaises(ValueError): ResearchAwardsSource(config)

    def test_discovery_rejects_partial_group_and_new_pagination(self):
        cards = [('Se Resultat', '/utlysninger/2026/first/', 'status--result-is-published')]
        for raw in (listing(cards).replace(b'(1 utlysninger)', b'(2 utlysninger)'),
                    listing(cards) + b'<a rel="next" href="?page=2">Neste</a>',
                    listing(cards).replace(b'proposal-group--header', b'new-header')):
            with self.subTest(raw=raw), self.assertRaises(SourceError):
                discovery(raw, [html()]).read_records()

    def test_bounded_batches_preserve_history_and_do_not_alert_old_initial_pages(self):
        from tests.test_change_sources import poll
        cards = [('Se Resultat', f'/utlysninger/2026/{name}/', 'status--result-is-published')
                 for name in ('a', 'b', 'c')]
        def page(project, title='Title'):
            return html(values=[str(project), 'Org', title, 'Tema', '100', 'date'])
        def make(cards, pages):
            return discovery(listing(cards), pages, max_discovery_calls=1)
        first = make(cards, [page(1)])
        state, alerts = poll(first)
        self.assertFalse(alerts)
        self.assertEqual(['research_discovery_batched'], first.coverage_warnings)
        self.assertEqual(2, first.get.call_count)
        second = make(cards, [page(2)])
        state, alerts = poll(second, state)
        self.assertFalse(alerts)  # initial baseline is per page, not per first run
        third = make(cards, [page(3)])
        state, alerts = poll(third, state)
        self.assertFalse(alerts)
        self.assertEqual(3, len(state['source_state']['records']['rows']))
        self.assertEqual(3, len(state['source_state']['research_discovery']['checked_at']))
        self.assertEqual([], state['source_state']['research_discovery']['baseline_pending'])
        fourth = make(cards, [page(1, 'Changed')])
        from dataclasses import replace
        fourth.config = replace(fourth.config, alert_on_update=True)
        state, alerts = poll(fourth, state)
        self.assertEqual(['Changed'], [a.item.title for a in alerts])
        new = ('Se Resultat', '/utlysninger/2026/d/', 'status--result-is-published')
        for project in (2, 3):
            state, alerts = poll(make([new, *cards], [page(project)]), state)
            self.assertFalse(alerts)
        # Old queue advances despite additions; newly published call is not
        # mistaken for an initial baseline when it reaches the head.
        state, alerts = poll(make([*cards, new], [page(1, 'Changed')]), state)
        self.assertFalse(alerts)
        state, alerts = poll(make([new, *cards], [page(4, 'New grant')]), state)
        self.assertEqual(['New grant'], [a.item.title for a in alerts])
        self.assertEqual(4, len(state['source_state']['records']['rows']))

    def test_existing_snapshot_migration_and_failed_batch_preserve_rows_and_cursor(self):
        from copy import deepcopy
        from tests.test_change_sources import poll
        cards = [('Se Resultat', f'/utlysninger/2026/{name}/', 'status--result-is-published')
                 for name in ('a', 'b', 'c')]
        def p(project, title='Title'):
            return html(values=[str(project), 'Org', title, '', '100', 'date'])
        first = discovery(listing(cards[:2]), [p(1), p(2)], max_discovery_calls=2)
        state, _ = poll(first)
        # Simulate the original full snapshot schema before batching.
        state['source_state'].pop('research_discovery')
        previous = deepcopy(state)
        interrupted = discovery(listing(cards), [p(3), b'<html>bad</html>'], max_discovery_calls=2)
        with self.assertRaises(SourceError):
            poll(interrupted, state)
        self.assertEqual(previous, state)
        # Retry starts with the same newly discovered page, then refreshes
        # one old page; the unvisited old page is retained without alert.
        retry = discovery(listing(cards), [p(3, 'Newly announced'), p(1)], max_discovery_calls=2)
        state, alerts = poll(retry, state)
        self.assertEqual(['Newly announced'], [a.item.title for a in alerts])
        self.assertEqual(3, len(state['source_state']['records']['rows']))
        self.assertEqual(2, len(state['source_state']['research_discovery']['checked_at']))
        self.assertEqual(['research_discovery_batched'], retry.coverage_warnings)
        after = discovery(listing(cards), [p(2), p(3, 'Newly announced')], max_discovery_calls=2)
        state, alerts = poll(after, state)
        self.assertFalse(alerts)
        self.assertEqual(3, len(state['source_state']['research_discovery']['checked_at']))

    def test_row_budget_defers_complete_pages_without_stalling_rotation(self):
        from tests.test_change_sources import poll
        def card(name):
            return ('Se Resultat', f'/utlysninger/2026/{name}/', 'status--result-is-published')
        def page(first, count, prefix='Project'):
            raw = html(values=[str(first), 'Org', f'{prefix} {first}', '', '100', 'date'])
            payload = raw.decode()
            start = payload.index('props: ') + len('props: ')
            props, end = json.JSONDecoder().raw_decode(payload[start:])
            table = props['sections'][0]['content']['tables'][0]['table']
            template = table['rows'][0]
            from copy import deepcopy
            table['rows'] = []
            for project in range(first, first+count):
                row = deepcopy(template)
                row[0]['value'] = str(project)
                row[2]['value'] = f'{prefix} {project}'
                table['rows'].append(row)
            return (payload[:start] + json.dumps(props) + payload[start+end:]).encode()
        def make(cards, pages):
            return discovery(listing(cards), pages, max_discovery_calls=3,
                             max_records=5, max_retained_records=20)
        a, b, c, d, e = map(card, 'abcde')
        url = 'https://www.forskningsradet.no/utlysninger/2026/'
        first = make([a,b,c], [page(1,3),page(4,3)])
        state, alerts = poll(first)
        self.assertFalse(alerts)
        progress = state['source_state']['research_discovery']
        self.assertEqual([url+'b/',url+'c/',url+'a/'], progress['queue'])
        self.assertEqual([url+'b/',url+'c/'], progress['baseline_pending'])
        self.assertEqual(3, len(state['source_state']['records']['rows']))
        self.assertIn('research_discovery_row_budget', first.coverage_warnings)
        # The deferred page is first even with a newly discovered call.
        second = make([d,a,b,c], [page(4,3),page(7,2)])
        state, alerts = poll(second,state)
        self.assertFalse(alerts)
        progress = state['source_state']['research_discovery']
        self.assertEqual([url+'a/',url+'d/',url+'b/',url+'c/'], progress['queue'])
        self.assertEqual([], progress['baseline_pending'])
        self.assertEqual(8, len(state['source_state']['records']['rows']))
        self.assertEqual(3, second.get.call_count)  # no extra fetch after exact cap
        # New pages are not initial baselines; prioritization cannot steal
        # the next older work's row capacity after a deferred batch.
        third = make([e,d,a,b,c], [page(1,3),page(9,2)])
        state, alerts = poll(third,state)
        self.assertEqual(['Project 9','Project 10'], [a.item.title for a in alerts])
        self.assertEqual(10, len(state['source_state']['records']['rows']))
        self.assertEqual(3, third.get.call_count)
        self.assertIn('research_discovery_row_budget', third.coverage_warnings)
        before = state['source_state']['records']['rows']
        # A known page has grown while queued behind another large page.
        # Do not replace its accepted snapshot with a partial observation.
        fourth = make([e,d,a,b,c], [page(4,3),page(7,3)])
        state, alerts = poll(fourth,state)
        self.assertFalse(alerts)
        self.assertEqual(before,state['source_state']['records']['rows'])
        self.assertEqual(url+'c/',state['source_state']['research_discovery']['queue'][0])
        fifth = make([e,d,a,b,c], [page(7,3),page(11,2)])
        state, alerts = poll(fifth,state)
        self.assertEqual(['Project 9','Project 11','Project 12'],
                         [a.item.title for a in alerts])
        self.assertEqual(13,len(state['source_state']['records']['rows']))
        # A single page that cannot fit the configured cap is a genuine error,
        # not a forever-deferred or silently truncated result.
        oversize = make([a], [page(1,6)])
        with self.assertRaisesRegex(SourceError,'results exceed max_records'):
            poll(oversize)

    def test_batch_retained_snapshot_bound_and_coverage_transition(self):
        from copy import deepcopy
        from tests.test_change_sources import poll
        cards = [('Se Resultat', f'/utlysninger/2026/{name}/', 'status--result-is-published')
                 for name in ('a', 'b', 'c')]
        def p(i):
            return html(values=[str(i), 'Org', f'Project {i}', '', '100', 'date'])
        first = discovery(listing(cards), [p(1)], max_discovery_calls=1, max_records=2)
        state, _ = poll(first)
        second = discovery(listing(cards), [p(2)], max_discovery_calls=1, max_records=2)
        state, _ = poll(second, state)
        previous = deepcopy(state)
        third = discovery(listing(cards), [p(3)], max_discovery_calls=1, max_records=2)
        with self.assertRaisesRegex(SourceError, 'retained results exceed'):
            poll(third, state)
        self.assertEqual(previous, state)
        # A smaller discovery listing does not establish removal of
        # earlier awards, or full coverage of previously listed pages.
        single = discovery(listing(cards[:1]), [b"<html>unavailable</html>"], max_discovery_calls=1, max_records=2)
        state, alerts = poll(single, state)
        self.assertFalse(alerts)
        self.assertEqual(['research_discovery_batched', 'research_unlisted_pages_unavailable',
                          'research_previous_pages_unlisted'], single.coverage_warnings)
        self.assertEqual(2, len(state['source_state']['records']['rows']))
        broken = deepcopy(state)
        broken['source_state']['research_discovery']['queue'] *= 2
        invalid = discovery(listing(cards[:1]), [p(1)], max_discovery_calls=1, max_records=2)
        with self.assertRaisesRegex(SourceError, 'Invalid private research discovery progress'):
            poll(invalid, broken)
        self.assertEqual(0, invalid.get.call_count)

    def test_disappearing_call_and_row_retained_without_realert_or_false_freshness(self):
        from tests.test_change_sources import poll
        def card(name):
            return ('Se Resultat', f'/utlysninger/2026/{name}/', 'status--result-is-published')
        def p(i, title):
            return html(values=[str(i), 'Org', title, '', '100', 'date'])
        def make(cards, pages):
            return discovery(listing(cards), pages)
        a, b = card('a'), card('b')
        state, alerts = poll(make([a, b], [p(1, 'One'), p(2, 'Two')]))
        self.assertFalse(alerts)
        disappearing = make([a], [p(3, 'Three'), b'<html>unavailable</html>'])
        items = disappearing.fetch_with_state(state)
        self.assertEqual(['Three'], [item.title for item in items])
        from watchtower.engine import evaluate
        state, alerts, _ = evaluate(disappearing.config, items, state, max_seen=3000)
        state = disappearing.augment_state(state)
        self.assertEqual(['Three'], [x.item.title for x in alerts])
        self.assertEqual(['research_unlisted_pages_unavailable', 'research_previous_pages_unlisted',
                          'research_previous_rows_absent'], disappearing.coverage_warnings)
        self.assertEqual(3, len(state['source_state']['records']['rows']))
        self.assertIn('https://www.forskningsradet.no/utlysninger/2026/b/',
                      state['source_state']['research_discovery']['checked_at'])
        returning = make([a, b], [p(1, 'One'), p(2, 'Two changed')])
        state, alerts = poll(returning, state)
        self.assertEqual(['Two changed'], [x.item.title for x in alerts])
        self.assertEqual(['research_previous_rows_absent'], returning.coverage_warnings)
        self.assertEqual(3, len(state['source_state']['records']['rows']))

    def test_unlisted_pending_baseline_survives_failure_and_is_quiet_when_read(self):
        from tests.test_change_sources import poll
        a = ('Se Resultat', '/utlysninger/2026/a/', 'status--result-is-published')
        b = ('Se Resultat', '/utlysninger/2026/b/', 'status--result-is-published')
        url = 'https://www.forskningsradet.no/utlysninger/2026/b/'
        def p(i, title):
            return html(values=[str(i), 'Org', title, '', '100', 'date'])
        state, _ = poll(discovery(listing([a, b]), [p(1, 'One')], max_discovery_calls=1))
        failed = discovery(listing([a]), [b'<html>maintenance</html>'], max_discovery_calls=1)
        state, alerts = poll(failed, state)
        progress = state['source_state']['research_discovery']
        self.assertIn(url, progress['baseline_pending'])
        self.assertNotIn(url, progress['checked_at'])
        self.assertFalse(alerts)
        # The listed call still gets its turn after the failure.
        state, alerts = poll(discovery(listing([a]), [p(1, 'One')], max_discovery_calls=1), state)
        self.assertFalse(alerts)
        recovered = discovery(listing([a]), [p(2, 'Two')], max_discovery_calls=1)
        state, alerts = poll(recovered, state)
        progress = state['source_state']['research_discovery']
        self.assertIn(url, progress['checked_at'])
        self.assertNotIn(url, progress['baseline_pending'])
        self.assertFalse(alerts)
        self.assertEqual(2, len(state['source_state']['records']['rows']))

    def test_unlisted_known_call_keeps_rotating_and_detects_actual_change(self):
        from tests.test_change_sources import poll
        a = ('Se Resultat', '/utlysninger/2026/a/', 'status--result-is-published')
        b = ('Se Resultat', '/utlysninger/2026/b/', 'status--result-is-published')
        def p(i, title):
            return html(values=[str(i), 'Org', title, '', '100', 'date'])
        state, _ = poll(discovery(listing([a, b]), [p(1, 'One'), p(2, 'Two')]))
        checked = discovery(listing([a]), [p(1, 'One'), p(2, 'Updated')])
        state, alerts = poll(checked, state)
        self.assertEqual(['Updated'], [a.item.title for a in alerts])
        self.assertEqual(['research_previous_pages_unlisted'], checked.coverage_warnings)
        _, alerts = poll(discovery(listing([a, b]), [p(1, 'One'), p(2, 'Updated')]), state)
        self.assertFalse(alerts)

    def test_batch_prioritizes_new_calls_without_starving_existing_queue(self):
        from tests.test_change_sources import poll
        def card(i):
            return ('Se Resultat', f'/utlysninger/2026/c{i}/', 'status--result-is-published')
        def p(i):
            return html(values=[str(i+1), 'Org', f'Project {i}', '', '100', 'date'])
        first = discovery(listing([card(i) for i in range(4)]), [p(0), p(1)], max_discovery_calls=2)
        state, _ = poll(first)
        for new_index, old_index in ((4, 2), (5, 3), (6, 0)):
            n = discovery(listing([card(i) for i in range(new_index+1)]),
                          [p(new_index), p(old_index)], max_discovery_calls=2)
            state, alerts = poll(n, state)
            self.assertIn(f'Project {new_index}', [a.item.title for a in alerts])
            checked = state['source_state']['research_discovery']['checked_at']
            self.assertIn(f'https://www.forskningsradet.no/utlysninger/2026/c{old_index}/', checked)
        self.assertEqual(7, len(state['source_state']['records']['rows']))

    def test_opt_in_rolling_year_preserves_scope_and_notifies_first_next_year_result(self):
        from datetime import datetime, timezone
        from unittest.mock import patch
        from tests.test_change_sources import poll
        def call(year, name):
            return ('Se Resultat', f'/utlysninger/{year}/{name}/', 'status--result-is-published')
        def p(i):
            return html(values=[str(i), 'Org', f'Grant {i}', '', '100', 'date'])
        prev, new = call(2026, 'old'), call(2027, 'new')
        with patch('watchtower.sources.research_awards.datetime', wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 12, 23, tzinfo=timezone.utc)
            original = discovery(listing([prev]), [p(1)])
            state, _ = poll(original)
            rolling = discovery(listing([prev, new]), [p(2), p(1)], rolling_discovery_years=True)
            self.assertEqual(original.scope, rolling.scope)
            state, alerts = poll(rolling, state)
            self.assertEqual(['Grant 2'], [x.item.title for x in alerts])
            self.assertEqual(2, len(state['source_state']['records']['rows']))
            clock.now.return_value = datetime(2027, 1, 1, tzinfo=timezone.utc)
            same = discovery(listing([prev, new]), [p(2), p(1)], rolling_discovery_years=True)
            self.assertEqual(original.scope, same.scope)
            state, alerts = poll(same, state)
            self.assertFalse(alerts)
            self.assertEqual(2, len(state['source_state']['records']['rows']))
            clock.now.return_value = datetime(2028, 1, 1, tzinfo=timezone.utc)
            expiry = discovery(listing([prev, new]), [p(2)], rolling_discovery_years=True)
            state, alerts = poll(expiry, state)
            self.assertFalse(alerts)
            self.assertEqual([], expiry.coverage_warnings)
            self.assertEqual(1, len(state['source_state']['records']['rows']))
            self.assertEqual(1, len(state['source_state']['research_discovery']['queue']))

    def test_retention_capacity_is_independent_of_poll_limit_and_scope(self):
        from tests.test_change_sources import poll
        cards = [('Se Resultat', f'/utlysninger/2026/{name}/', 'status--result-is-published')
                 for name in ('a', 'b', 'c')]
        def p(i):
            return html(values=[str(i), 'Org', f'Grant {i}', '', '100', 'date'])
        first = discovery(listing(cards), [p(1)], max_discovery_calls=1, max_records=2)
        state, _ = poll(first)
        for i in (2, 3):
            next_source = discovery(listing(cards), [p(i)], max_discovery_calls=1,
                                    max_records=2, max_retained_records=3)
            self.assertEqual(first.scope, next_source.scope)
            state, _ = poll(next_source, state)
            self.assertEqual(2, next_source.get.call_count)
        self.assertEqual(3, len(state['source_state']['records']['rows']))
        with self.assertRaises(ValueError):
            discovery(listing(cards), [], max_records=2, max_retained_records=1)

    def test_rolling_discovery_requires_explicit_single_anchor(self):
        for options in ({"rolling_discovery_years": "yes"},
                        {"rolling_discovery_years": True, "discovery_years": [2025, 2026]},
                        {"rolling_discovery_years": True, "discover_results": False}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                discovery(listing([]), [], **options)

    def test_notification_routing_preserves_rows_scope_and_history(self):
        from dataclasses import replace
        from tests.test_change_sources import poll
        from unittest.mock import patch
        from datetime import datetime, timezone
        # Equality here concerns persisted state, not which wall-clock
        # second each synthetic poll happens to execute in.
        clock_patch = patch('watchtower.sources.research_awards.datetime', wraps=datetime)
        clock = clock_patch.start()
        self.addCleanup(clock_patch.stop)
        clock.now.return_value = datetime(2026, 12, 23, tzinfo=timezone.utc)
        url = 'https://www.forskningsradet.no/utlysninger/2026/first/'
        cards = [('Se Resultat', url, 'status--result-is-published')]
        plain = discovery(listing(cards), [html()])
        routed = discovery(listing(cards), [html()], suppress_call_urls=[url])
        self.assertEqual(plain.scope, routed.scope)
        first, alerts = poll(plain)
        routed_first, routed_alerts = poll(routed)
        self.assertEqual(first, routed_first)
        self.assertEqual([], alerts); self.assertEqual([], routed_alerts)
        changed = html(values=['363504', 'Changed institution', 'Prosjekt', 'Tema', '20000000', 'date'])
        plain = discovery(listing(cards), [changed])
        routed = discovery(listing(cards), [changed], suppress_call_urls=[url])
        next_plain, alerts = poll(plain, first)
        next_routed, routed_alerts = poll(routed, first)
        self.assertEqual(next_plain, next_routed)
        self.assertEqual(1, len(alerts)); self.assertEqual([], routed_alerts)
        with self.assertRaises(ValueError):
            discovery(listing(cards), [], suppress_call_urls=['https://example.test/x/'])
