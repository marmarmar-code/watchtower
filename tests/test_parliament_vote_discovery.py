from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from unittest.mock import Mock
import unittest

from tests.test_change_sources import poll, response
from watchtower.config import FilterRule, SourceConfig
from watchtower.sources.common import SourceError
from watchtower.sources.parliament_vote_discovery import ParliamentVoteDiscoverySource, _votes, _proposals

NS = 'xmlns="http://data.stortinget.no"'


def config(**options):
    return SourceConfig(id="vote-discovery", kind="parliament_vote_discovery", label="Nye voteringer",
                        urls=(), filters=FilterRule(match_all=True), options={"lookback_days": 30,
                        "max_sessions": 2, "max_meetings": 40, "max_cases": 200,
                        "max_records": 1000, "allow_empty": True, **options})


def source(replies, **options):
    item = ParliamentVoteDiscoverySource(config(**options))
    item.get = Mock(side_effect=[response(value.encode()) for value in replies])
    return item


def dates():
    today = datetime.now(timezone.utc).date()
    return today, today - timedelta(days=1), today - timedelta(days=60)


def sessions():
    today, _, old = dates()
    return f'''<sesjoner_oversikt {NS}><innevaerende_sesjon><id>2026-2027</id>
      <fra>{old.isoformat()}T00:00:00</fra><til>{(today + timedelta(days=300)).isoformat()}T23:59:00</til>
      </innevaerende_sesjon><sesjoner_liste><sesjon><id>2026-2027</id>
      <fra>{old.isoformat()}T00:00:00</fra><til>{(today + timedelta(days=300)).isoformat()}T23:59:00</til>
      </sesjon></sesjoner_liste></sesjoner_oversikt>'''


def meetings(ids=(10,)):
    today, recent, old = dates()
    rows = ''.join(f'<mote><id>{identifier}</id><mote_dato_tid>{recent.isoformat()}T10:00:00</mote_dato_tid></mote>'
                   for identifier in ids)
    rows += f'<mote><id>-1</id><mote_dato_tid>{today.isoformat()}T10:00:00</mote_dato_tid></mote>'
    rows += f'<mote><id>99</id><mote_dato_tid>{old.isoformat()}T10:00:00</mote_dato_tid></mote>'
    return f'<mote_oversikt {NS}><sesjon_id>2026-2027</sesjon_id><moter_liste>{rows}</moter_liste></mote_oversikt>'


def agenda(meeting=10, cases=((100, "Sak A"),)):
    _, recent, _ = dates()
    rows = ''.join(f'<dagsordensak><sak_id>{case}</sak_id><dagsordensak_tekst>{title}</dagsordensak_tekst></dagsordensak>'
                   for case, title in cases)
    return f'''<mote_dagsorden_oversikt {NS}><mote_id>{meeting}</mote_id>
      <mote_dato_tid>{recent.isoformat()}T10:00:00</mote_dato_tid>
      <dagsordensak_liste>{rows}</dagsordensak_liste></mote_dagsorden_oversikt>'''


def votes(case=100, vote_id=700, topic="Forslaget", adopted="true"):
    _, recent, _ = dates()
    row = f'''<sak_votering><sak_id>{case}</sak_id><votering_id>{vote_id}</votering_id>
      <votering_tid>{recent.isoformat()}T12:00:00</votering_tid><votering_tema>{topic}</votering_tema>
      <vedtatt>{adopted}</vedtatt><personlig_votering>true</personlig_votering>
      <antall_for>90</antall_for><antall_mot>70</antall_mot><antall_ikke_tilstede>9</antall_ikke_tilstede>
      <votering_resultat_type>manuell</votering_resultat_type></sak_votering>'''
    return f'<sak_votering_oversikt {NS}><sak_id>{case}</sak_id><sak_votering_liste>{row}</sak_votering_liste></sak_votering_oversikt>'

def proposals(vote_id, text="Relevant transport proposal"):
    body = f"<forslag_tekst>{text}</forslag_tekst>"
    return (f'<voteringsforslag_oversikt {NS}><votering_id>{vote_id}</votering_id>'
            f'<voteringsforslag_liste><voteringsforslag><forslag_id>40001</forslag_id>{body}'
            '</voteringsforslag></voteringsforslag_liste></voteringsforslag_oversikt>')

def combined_votes(ids):
    rows = ''.join(votes(vote_id=i).split('<sak_votering_liste>')[1].split('</sak_votering_liste>')[0]
                   for i in ids)
    return f'<sak_votering_oversikt {NS}><sak_id>100</sak_id><sak_votering_liste>{rows}</sak_votering_liste></sak_votering_oversikt>'

def selective(replies):
    s = source(replies)
    s.config = replace(s.config, filters=FilterRule(include_any=("transport",)), alert_on_update=True)
    return s


class ParliamentVoteDiscoveryTests(unittest.TestCase):
    def test_discovers_and_aggregates_one_vote_across_cases(self):
        item = source([sessions(), meetings(), agenda(cases=((100, "Sak A"), (101, "Sak B"))),
                       votes(100), votes(101)])
        rows = item.read_records()
        self.assertEqual(1, len(rows)); self.assertEqual("700", rows[0]["key"])
        self.assertEqual([100, 101], rows[0]["case_ids"])
        self.assertEqual("Sak A | Sak B", rows[0]["case_titles"])
        self.assertIsNone(rows[0]["published"])
        self.assertEqual(5, item.get.call_count)

    def test_baseline_and_repeat_are_quiet(self):
        replies = [sessions(), meetings(), agenda(), votes()]
        state, alerts = poll(source(replies)); self.assertEqual([], alerts)
        repeated, alerts = poll(source(replies), state)
        self.assertEqual([], alerts); self.assertEqual(state["source_state"], repeated["source_state"])

    def test_case_context_can_shrink_quietly_but_outcome_change_alerts(self):
        first = [sessions(), meetings(), agenda(cases=((100, "Sak A"), (101, "Sak B"))),
                 votes(100), votes(101)]
        state, _ = poll(source(first))
        one_case = [sessions(), meetings(), agenda(cases=((100, "Sak A"),)), votes(100)]
        state, alerts = poll(source(one_case), state)
        self.assertEqual([], alerts)
        self.assertEqual([100], state["source_state"]["records"]["rows"]["700"]["row"]["case_ids"])
        changed = [sessions(), meetings(), agenda(cases=((100, "Sak A"),)), votes(100, adopted="false")]
        _, alerts = poll(source(changed), state)
        self.assertEqual(1, len(alerts)); self.assertIn("Ja → Nei", " ".join(alerts[0].item.alert_details))

    def test_same_case_with_different_agenda_wording_preserves_votes(self):
        item = source([sessions(), meetings((10, 11)),
                       agenda(10, ((100, "Første tittel"),)),
                       agenda(11, ((100, "Alternativ tittel"),)),
                       votes(100)])
        rows = item.read_records()
        self.assertEqual(1, len(rows))
        self.assertEqual([100], rows[0]["case_ids"])
        self.assertEqual("Alternativ tittel | Første tittel", rows[0]["case_titles"])
        self.assertTrue(rows[0]["fields"]["adopted"])

    def test_repeated_case_in_one_agenda_queries_votes_once(self):
        entries = ((100, "Sak B"), (100, "Sak A"), (100, "Sak A"))
        item = source([sessions(), meetings(), agenda(cases=entries), votes()], max_cases=1)
        rows = item.read_records()
        self.assertEqual(1, len(rows))
        self.assertEqual([100], rows[0]["case_ids"])
        self.assertEqual("Sak A | Sak B", rows[0]["case_titles"])
        self.assertEqual(4, item.get.call_count)

    def test_repeated_agenda_case_still_validates_every_title(self):
        entries = ((100, "Sak A"), (100, ""))
        with self.assertRaises(SourceError):
            source([sessions(), meetings(), agenda(cases=entries)]).read_records()

    def test_conflicting_shared_vote_fails(self):
        item = source([sessions(), meetings(), agenda(cases=((100, "A"), (101, "B"))),
                       votes(100), votes(101, adopted="false")])
        with self.assertRaisesRegex(SourceError, "conflicting fields"):
            item.read_records()

    def test_sanitized_vote_fixture_preserves_result_structure(self):
        raw = (Path(__file__).parent / "fixtures" / "event_sources" /
               "parliament-votes-sanitized.xml").read_bytes()
        item = ParliamentVoteDiscoverySource(config())
        item.get = Mock(return_value=response(raw))
        rows = _votes(item, 200314)
        self.assertEqual(31, len(rows))
        self.assertEqual(("28470", "28500"), (rows[0][0], rows[-1][0]))

    def test_empty_vote_list_is_valid(self):
        empty = f'<sak_votering_oversikt {NS}><sak_id>100</sak_id><sak_votering_liste /></sak_votering_oversikt>'
        self.assertEqual([], source([sessions(), meetings(), agenda(), empty]).read_records())

    def test_echo_schema_dates_and_bounds_fail_closed(self):
        wrong_session = meetings().replace("2026-2027", "2025-2026")
        with self.assertRaises(SourceError): source([sessions(), wrong_session]).read_records()
        wrong_meeting = agenda().replace("<mote_id>10", "<mote_id>11")
        with self.assertRaises(SourceError): source([sessions(), meetings(), wrong_meeting]).read_records()
        bad_date = meetings().replace("T10:00:00", "", 1)
        with self.assertRaises(SourceError): source([sessions(), bad_date]).read_records()
        with self.assertRaisesRegex(SourceError, "max_meetings"):
            source([sessions(), meetings((10, 11))], max_meetings=1).read_records()
        many_cases = tuple((value, str(value)) for value in range(100, 102))
        with self.assertRaisesRegex(SourceError, "max_cases"):
            source([sessions(), meetings(), agenda(cases=many_cases)], max_cases=1).read_records()

    def test_sessions_must_cover_the_whole_window_and_have_valid_ranges(self):
        today, _, old = dates()
        gap = f'''<sesjoner_oversikt {NS}><innevaerende_sesjon><id>2026-2027</id>
          <fra>{old.isoformat()}T00:00:00</fra><til>{old.isoformat()}T23:59:00</til>
          </innevaerende_sesjon><sesjoner_liste /></sesjoner_oversikt>'''
        with self.assertRaisesRegex(SourceError, "cover"):
            source([gap]).read_records()
        reversed_range = sessions().replace(
            f"<til>{(today + timedelta(days=300)).isoformat()}T23:59:00</til>",
            f"<til>{(old - timedelta(days=1)).isoformat()}T23:59:00</til>")
        with self.assertRaisesRegex(SourceError, "cover"):
            source([reversed_range]).read_records()

    def test_duplicate_and_invalid_vote_identity_fail(self):
        base = votes()
        row = base.split("<sak_votering_liste>", 1)[1].split("</sak_votering_liste>", 1)[0]
        duplicate = base.replace("</sak_votering_liste>", row + "</sak_votering_liste>")
        with self.assertRaises(SourceError):
            source([sessions(), meetings(), agenda(), duplicate]).read_records()
        invalid = votes(vote_id=0)
        with self.assertRaises(SourceError): source([sessions(), meetings(), agenda(), invalid]).read_records()

    def test_context_for_new_unmatched_vote_not_legacy_or_seen(self):
        baseline = selective([sessions(), meetings(), agenda(), votes()])
        state, alerts = poll(baseline)
        self.assertFalse(alerts)
        self.assertEqual(4, baseline.get.call_count)
        new = selective([sessions(), meetings(), agenda(), combined_votes([700,701]), proposals(701)])
        state, alerts = poll(new, state)
        self.assertEqual(1, len(alerts))
        self.assertIn("701", alerts[0].item.title)
        self.assertIn("transport", alerts[0].item.text)
        repeated = selective([sessions(), meetings(), agenda(), combined_votes([700,701])])
        state, alerts = poll(repeated, state)
        self.assertFalse(alerts)
        self.assertEqual(4, repeated.get.call_count)

    def test_pending_context_is_not_seen_until_checked_and_failed_request_rotates(self):
        state, _ = poll(selective([sessions(), meetings(), agenda(), votes()]))
        ids = list(range(700, 713))
        many = selective([sessions(), meetings(), agenda(), combined_votes(ids),
                          *[proposals(i, "Other proposal") for i in range(701,711)]])
        state, alerts = poll(many, state)
        self.assertFalse(alerts)
        self.assertEqual(14, many.get.call_count)
        self.assertEqual(["711", "712"], list(state["source_state"]["vote_proposals"]["pending"]))
        self.assertEqual(11, len(state["seen"]))
        self.assertIn("parliament_proposal_context_pending", many.coverage_warnings)
        state = json.loads(json.dumps(state, sort_keys=True))
        retry = selective([sessions(), meetings(), agenda(), combined_votes(ids),
                           '<html/>', proposals(712)])
        state, alerts = poll(retry, state)
        self.assertEqual(1, len(alerts))
        self.assertIn("712", alerts[0].item.title)
        self.assertEqual(["711"], list(state["source_state"]["vote_proposals"]["pending"]))
        # Pending context is retained even after the vote leaves the window.
        finish = selective([sessions(), meetings(), agenda(), votes(), proposals(711)])
        state, alerts = poll(finish, state)
        self.assertEqual(1, len(alerts))
        self.assertIn("711", alerts[0].item.title)
        self.assertFalse(state["source_state"]["vote_proposals"]["pending"])
        self.assertFalse(finish.coverage_warnings)

    def test_failed_queue_rotation_survives_sorted_state_serialization(self):
        state, _ = poll(selective([sessions(), meetings(), agenda(), votes()]))
        ids = list(range(700, 713))
        failed = selective([sessions(), meetings(), agenda(), combined_votes(ids),
                            *['<html/>'] * 10])
        state, alerts = poll(failed, state)
        self.assertFalse(alerts)
        self.assertEqual(["711", "712"], state["source_state"]["vote_proposals"]["order"][:2])
        state = json.loads(json.dumps(state, sort_keys=True))
        after = selective([sessions(), meetings(), agenda(), combined_votes(ids),
                           proposals(711), proposals(712),
                           *[proposals(i, "Other") for i in range(701,709)]])
        state, alerts = poll(after, state)
        self.assertEqual(2, len(alerts))
        self.assertEqual(["709", "710"], state["source_state"]["vote_proposals"]["order"])

    def test_already_matching_outcome_never_waits_for_context(self):
        state, _ = poll(selective([sessions(), meetings(), agenda(), votes()]))
        changed = selective([sessions(), meetings(), agenda(), votes(topic="Transport reform")])
        state, alerts = poll(changed, state)
        self.assertEqual(1, len(alerts))
        self.assertEqual(4, changed.get.call_count)
        self.assertFalse(changed.coverage_warnings)

    def test_legacy_snapshot_is_not_replayed_when_context_support_arrives(self):
        state, _ = poll(selective([sessions(), meetings(), agenda(), votes()]))
        state["source_state"].pop("vote_proposals")
        same = selective([sessions(), meetings(), agenda(), votes()])
        _, alerts = poll(same, state)
        self.assertFalse(alerts)
        self.assertEqual(4, same.get.call_count)

    def test_proposal_missing_text_has_visible_coverage_warning(self):
        state, _ = poll(selective([sessions(), meetings(), agenda(), votes()]))
        item = selective([sessions(), meetings(), agenda(), combined_votes([700,701]), proposals(701, "")])
        state, alerts = poll(item, state)
        self.assertFalse(alerts)
        self.assertIn("parliament_proposal_text_missing", item.coverage_warnings)
        next_source = selective([sessions(), meetings(), agenda(), combined_votes([700,701])])
        state, alerts = poll(next_source, state)
        self.assertFalse(alerts)
        self.assertIn("parliament_proposal_text_missing", next_source.coverage_warnings)

    def test_proposals_validate_echo_and_schema(self):
        for raw in (proposals(702), proposals(701).replace("<forslag_id>40001", "<forslag_id>0"),
                    proposals(701).replace("<forslag_tekst>", "<other>").replace("</forslag_tekst>", "</other>")):
            s = source([raw])
            with self.assertRaises(SourceError):
                _proposals(s, "701")

    def test_configuration_rejects_urls_types_and_removals(self):
        invalid = [config(lookback_days=True), config(max_sessions=4), config(events=["removed"]),
                   config(complete_snapshot=True), SourceConfig(id="v", kind="parliament_vote_discovery",
                   label="V", urls=("https://example.test",), filters=FilterRule(match_all=True),
                   options={"lookback_days": 30})]
        for candidate in invalid:
            with self.assertRaises(ValueError): ParliamentVoteDiscoverySource(candidate)


if __name__ == "__main__": unittest.main()
