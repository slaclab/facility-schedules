import json
import shutil
import tempfile
import unittest
from datetime import UTC, date, datetime
from functools import cache
from pathlib import Path
from typing import get_args
from unittest.mock import patch
from uuid import UUID

from pydantic import ValidationError
from urllib3 import HTTPResponse

from grids import fetch_grid
from models import (
    LCLS,
    PDF_ROOT,
    ActiveConfig,
    Beam,
    CalendarName,
    CycleEvidence,
    Grid,
    GridSlot,
    IdentityMatch,
    Instrument,
    Roster,
    RosterEntry,
    Schedule,
    ScheduleSource,
    Shift,
)
from page import SCHEDULES
from rosters import person
from store import Archive
from sync import main, owning_cycle, refresh
from test_evidence import calendar_event, local
from test_grids import RED, Sheet
from test_page import HUTCHES, schedules_page

SETTINGS = {
    "cycle": "run27",
    "pdf": "2026-11/example.pdf",
    "start": "2026-09-01",
    "end_exclusive": "2027-06-01",
    "calendars": {"MFX": "example"},
}
CONFIG = ActiveConfig.model_validate_json(json.dumps(SETTINGS))
EVENT = """UID:internal-id
LAST-MODIFIED:20260831T220000Z
DTSTART:20260901T070000Z
DTEND:20260901T190000Z
SUMMARY:MFX 1012510 Example (Contact)
DESCRIPTION:private notes"""


@cache
def printed(label: str) -> bytes:
    sheet = Sheet()
    day, _ = sheet.month(date(2026, 9, 1), ["Day", "Night"])
    sheet.bar(day, 1, 1, RED, (1, label))
    # The rest of CONFIG's window.
    for month in range(9, 17):
        sheet.month(date(2026 + month // 12, month % 12 + 1, 1), ["Day", "Night"])
    sheet.legend({"MFX": RED})
    return sheet.pdf()


def pdf(label: str = "1012510") -> HTTPResponse:
    return HTTPResponse(
        status=200, headers={"Content-Type": "application/pdf"}, body=printed(label)
    )


def feed(*events: str) -> HTTPResponse:
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0"]
    for event in events:
        lines.extend(["BEGIN:VEVENT", event, "END:VEVENT"])
    lines.append("END:VCALENDAR")
    return HTTPResponse(
        status=200,
        headers={"Content-Type": "text/calendar; charset=utf-8"},
        body=("\n".join(lines) + "\n").replace("\n", "\r\n").encode(),
    )


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.archive = Archive(self.directory)
        self.request = self.enterContext(patch("urllib3.request"))

    def refresh(self, config: ActiveConfig) -> Path:
        grid = fetch_grid(config.cycle, config.url)
        refresh(self.archive, config.calendars, [grid], config.start)
        return self.archive.schedules.path(config.cycle)

    def test_private_fields_never_reach_the_snapshot(self):
        self.request.side_effect = [
            pdf(),
            feed(
                "UID:cancelled\nSTATUS:CANCELLED",
                "UID:all-day\nDTSTART;VALUE=DATE:20261201\nDTEND;VALUE=DATE:20261202",
                "UID:early\nDTSTART:20260901T065959Z\nDTEND:20260901T090000Z",
                "UID:late\nDTSTART:20270601T070000Z\nDTEND:20270601T080000Z",
                EVENT,
            ),
        ]
        path = self.refresh(CONFIG)
        archived = Schedule.model_validate_json(path.read_bytes())
        self.assertEqual(archived.cycle, path.stem)
        snapshot = json.loads(path.read_text())
        self.assertEqual(UUID(snapshot["events"][0].pop("id")).version, 5)
        self.assertEqual(
            snapshot,
            {
                "schema_version": 1,
                "facility": "lcls",
                "cycle": "run27",
                "start_time": None,
                "end_time": None,
                "source": {
                    "schedule": "https://lcls.slac.stanford.edu/sites/default/files/2026-11/example.pdf"
                },
                "events": [
                    {
                        "calendar": "MFX",
                        "instrument": "mfx",
                        "proposal_id": "1012510",
                        "start": "2026-09-01T07:00:00+00:00",
                        "end": "2026-09-01T19:00:00+00:00",
                        "last_modified": "2026-08-31T22:00:00+00:00",
                        "cycle_evidence": "pdf_date",
                        "quality_flags": [],
                    }
                ],
            },
        )

    def test_intersects_flags_only_rival_proposals_in_one_calendar(self):
        def event(uid: str, start: str, end: str, summary: str) -> str:
            return EVENT.replace("internal-id", uid).replace(
                "DTSTART:20260901T070000Z\nDTEND:20260901T190000Z\n"
                "SUMMARY:MFX 1012510 Example (Contact)",
                f"DTSTART:{start}\nDTEND:{end}\nSUMMARY:{summary}",
            )

        config = CONFIG.model_copy(update={"calendars": {"MFX": "a", "CXI": "b"}})
        # The no-proposal day ends last, hiding the shift from a naive sweep.
        day = event("day", "20260901T070000Z", "20260902T070000Z", "MFX checkout")
        repeat = event("repeat", "20260901T080000Z", "20260901T090000Z", "1012510")
        rival = event("rival", "20260901T180000Z", "20260901T210000Z", "1012511")
        later = event("later", "20260902T070000Z", "20260902T190000Z", "1012511")
        other = event("other", "20260901T070000Z", "20260901T190000Z", "1012511")
        self.request.side_effect = [
            pdf(),
            feed(later, rival, repeat, day, EVENT),
            feed(other),
        ]
        path = self.refresh(config)
        events = json.loads(path.read_text())["events"]
        self.assertEqual(
            [(e["calendar"], e["proposal_id"], e["quality_flags"]) for e in events],
            [
                ("CXI", "1012511", []),
                ("MFX", "1012510", ["intersects"]),
                ("MFX", None, ["multi_day"]),
                ("MFX", "1012510", []),
                ("MFX", "1012511", ["intersects"]),
                ("MFX", "1012511", []),
            ],
        )

    def test_recurrence_respects_dst_exclusions_moves_and_cancellations(self):
        self.request.side_effect = [
            pdf(),
            feed(
                """UID:series
LAST-MODIFIED:20261001T070000Z
DTSTART;TZID=America/Los_Angeles:20261031T060000
DTEND;TZID=America/Los_Angeles:20261031T180000
RRULE:FREQ=DAILY;COUNT=5
EXDATE;TZID=America/Los_Angeles:20261102T060000""",
                """UID:series
LAST-MODIFIED:20261102T210000Z
RECURRENCE-ID;TZID=America/Los_Angeles:20261103T060000
DTSTART:20261103T160000Z
DTEND:20261104T020000Z""",
                """UID:series
RECURRENCE-ID;TZID=America/Los_Angeles:20261104T060000
STATUS:CANCELLED""",
            ),
        ]
        path = self.refresh(CONFIG)
        events = json.loads(path.read_text())["events"]
        self.assertEqual(events[-1]["last_modified"], "2026-11-02T21:00:00+00:00")
        self.assertEqual(
            [e["start"] for e in events],
            [
                "2026-10-31T13:00:00+00:00",
                "2026-11-01T14:00:00+00:00",
                "2026-11-03T16:00:00+00:00",
            ],
        )

    def test_event_ids_survive_moves_and_distinguish_occurrences(self):
        series = EVENT.replace("internal-id", "series") + "\nRRULE:FREQ=DAILY;COUNT=2"
        moved = EVENT.replace("20260901", "20260903").replace("20260831", "20260902")
        exception = (
            moved.replace("internal-id", "series") + "\nRECURRENCE-ID:20260902T070000Z"
        )
        self.request.side_effect = [
            pdf(),
            feed(EVENT, series),
            pdf(),
            feed(moved, series, exception),
        ]
        path = self.refresh(CONFIG)
        old = json.loads(path.read_text())["events"]
        self.refresh(CONFIG)
        new = json.loads(path.read_text())["events"]
        self.assertEqual(len({e["id"] for e in old}), 3)
        self.assertCountEqual([e["id"] for e in old], [e["id"] for e in new])
        self.assertEqual(
            [e["cycle_evidence"] for e in new],
            ["pdf_date", "pdf_proposal", "pdf_proposal"],
        )

    def test_elapsed_hours_survive_clock_changes(self):
        self.request.side_effect = [
            pdf(),
            feed(
                """UID:fall
LAST-MODIFIED:20261001T070000Z
DTSTART;TZID=America/Los_Angeles:20261030T180000
DTEND;TZID=America/Los_Angeles:20261031T060000
RRULE:FREQ=DAILY;COUNT=2""",
                """UID:spring
LAST-MODIFIED:20261001T070000Z
DTSTART;TZID=America/Los_Angeles:20270312T180000
DTEND;TZID=America/Los_Angeles:20270313T060000
RRULE:FREQ=DAILY;COUNT=2""",
            ),
        ]
        path = self.refresh(CONFIG)
        self.assertEqual(
            [e["end"] for e in json.loads(path.read_bytes())["events"]],
            [
                "2026-10-31T13:00:00+00:00",
                "2026-11-01T13:00:00+00:00",
                "2027-03-13T14:00:00+00:00",
                "2027-03-14T14:00:00+00:00",
            ],
        )

    def test_cancelled_series_suppresses_moved_occurrences(self):
        moved = (
            EVENT.replace("20260901", "20260904") + "\nRECURRENCE-ID:20260902T070000Z"
        )
        single = EVENT.replace("internal-id", "single") + "\nSTATUS:cancelled "
        kept = EVENT.replace("internal-id", "kept")
        for master in ["UID:internal-id", EVENT + "\nRRULE:FREQ=DAILY;COUNT=2"]:
            with self.subTest(master=master):
                self.request.side_effect = [
                    pdf(),
                    feed(moved, single, kept, master + "\nSTATUS:CANCELLED"),
                ]
                path = self.refresh(CONFIG)
                rows = json.loads(path.read_bytes())["events"]
                self.assertEqual(
                    [r["start"] for r in rows], ["2026-09-01T07:00:00+00:00"]
                )

    def test_grid_without_proposals_preserves_previous_files(self):
        self.request.side_effect = [pdf(), feed(EVENT), pdf("COMM")]
        path = self.refresh(CONFIG)
        grid = self.directory / "xray/grids/run27.json"
        self.assertEqual(Grid.model_validate_json(grid.read_bytes()).cycle, "run27")
        previous = path.read_bytes(), grid.read_bytes()
        with self.assertRaisesRegex(ValueError, "no proposals in the grid"):
            self.refresh(CONFIG)
        self.assertEqual((path.read_bytes(), grid.read_bytes()), previous)

    def test_wrong_cycle_baseline_is_not_overwritten(self):
        self.request.side_effect = [pdf(), feed(EVENT), pdf(), feed(EVENT)]
        path = self.refresh(CONFIG)
        previous = path.read_bytes().replace(b"run27", b"run26")
        path.write_bytes(previous)
        with self.assertRaisesRegex(ValueError, "cycle"):
            self.refresh(CONFIG)
        self.assertEqual(path.read_bytes(), previous)

    def test_distinct_sources_and_deterministic_replays(self):
        config = CONFIG.model_copy(
            update={"calendars": {"qRIXS-SC": "a", "chemRIXS-NC": "b"}}
        )
        other = EVENT.replace("internal-id", "other").replace(
            "1012510", "Commissioning"
        )
        previous = None
        for items in ([EVENT, other], [other, EVENT]):
            self.request.side_effect = [pdf(), feed(*items), feed(EVENT)]
            path = self.refresh(config)
            if previous:
                self.assertEqual(path.read_bytes(), previous)
            previous = path.read_bytes()
        events = json.loads(previous)["events"]
        self.assertEqual(len({e["id"] for e in events}), 3)
        self.assertEqual(events[1]["cycle_evidence"], "date_only")
        self.assertEqual([e["instrument"] for e in events], ["rix"] * 3)
        self.assertEqual(
            [e["proposal_id"] for e in events], ["1012510", None, "1012510"]
        )

    def test_failed_or_incomplete_refresh_preserves_previous_file(self):
        config = CONFIG.model_copy(update={"calendars": {"MFX": "a", "CXI": "b"}})
        self.request.side_effect = [pdf(), feed(EVENT), feed(EVENT)]
        path = self.refresh(config)
        previous = path.read_bytes()
        for failure, message in [
            (HTTPResponse(status=400, body=b"private notes"), "CXI: HTTP 400"),
            (feed(), "Previously populated"),
            (pdf(), "CXI: expected text/calendar"),
            (
                HTTPResponse(
                    status=200,
                    headers={"Content-Type": "text/calendar"},
                    body=b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\n",
                ),
                "malformed iCalendar",
            ),
            (
                feed(EVENT.replace("20260901T070000Z", "private notes")),
                "CXI: invalid iCalendar.*DTSTART",
            ),
            (
                feed(EVENT.replace("20260901T190000Z", "private notes")),
                "CXI 2026-09-01T07:00:00.*DTEND",
            ),
            (feed(EVENT, EVENT), "duplicate occurrence"),
            (feed(EVENT + "\nSUMMARY:private notes"), "duplicate SUMMARY"),
            (feed(EVENT + "\nUID:private notes"), "duplicate UID"),
            (feed(EVENT.replace("070000Z", "070000")), "DTSTART requires"),
            (
                feed(
                    EVENT.replace(
                        "DTSTART:20260901T070000Z", "DTSTART;VALUE=DATE:20260901"
                    )
                ),
                "DTEND and DTSTART",
            ),
            (
                feed(EVENT.replace("DTEND:20260901T190000Z", "DURATION:PT1H")),
                "unsupported DURATION",
            ),
            (feed(EVENT.replace("DTEND:20260901T190000Z\n", "")), "missing DTSTART"),
            (
                feed(EVENT.replace("LAST-MODIFIED:20260831T220000Z\n", "")),
                "missing LAST-MODIFIED",
            ),
            (
                feed(EVENT.replace("190000Z", "060000Z")),
                "CXI 2026-09-01T07:00:00.*DTEND precedes DTSTART",
            ),
            (
                feed(
                    EVENT.replace("20260901T070000Z", "20270601T080000Z").replace(
                        "20260901T190000Z", "20270601T060000Z"
                    )
                ),
                "CXI 2027-06-01T08:00:00.*DTEND precedes DTSTART",
            ),
        ]:
            with self.subTest(message=message):
                self.request.side_effect = [pdf(), feed(EVENT), failure]
                with self.assertRaisesRegex(
                    (RuntimeError, ValueError), message
                ) as error:
                    self.refresh(config)
                self.assertNotIn("private notes", str(error.exception))
                self.assertEqual(path.read_bytes(), previous)

    def test_zero_duration_is_not_beamtime(self):
        instant = EVENT.replace("internal-id", "instant").replace("190000Z", "070000Z")
        self.request.side_effect = [pdf(), feed(instant, EVENT)]
        path = self.refresh(CONFIG)
        events = json.loads(path.read_text())["events"]
        self.assertEqual([e["end"] for e in events], ["2026-09-01T19:00:00+00:00"])
        previous = path.read_bytes()
        self.request.side_effect = [pdf(), feed(instant)]
        with self.assertRaisesRegex(
            ValueError, "now empty.*delete lcls/xray/cycles/run27.json on main"
        ):
            self.refresh(CONFIG)
        self.assertEqual(path.read_bytes(), previous)
        # Deleting the snapshot accepts the cleared calendar.
        path.unlink()
        self.request.side_effect = [pdf(), feed(instant)]
        self.assertFalse(self.refresh(CONFIG).exists())

    def test_invalid_recurrence_is_not_silently_reinterpreted(self):
        for recurrence, field in [
            ("RRULE:FREQ=DAILY;COUNT=0", "RRULE"),
            ("RRULE:FREQ=DAILY;INTERVAL=0;COUNT=3", "RRULE"),
            ("RRULE:FREQ=DAILY;COUNT=3;UNTIL=20260902T070000Z", "RRULE"),
            ("RRULE:FREQ=DAILY;UNTIL=20260903T070000", "UNTIL"),
            ("RRULE:FREQ=DAILY;COUNT=3\nEXDATE:20260902T070000", "EXDATE"),
            ("RDATE:20260903T070000Z", "unsupported RDATE"),
            (
                "RECURRENCE-ID;RANGE=THISANDFUTURE:20260902T070000Z",
                "unsupported RANGE",
            ),
            ("RECURRENCE-ID:20260902T070000", "RECURRENCE-ID"),
        ]:
            with self.subTest(recurrence=recurrence):
                self.request.side_effect = [pdf(), feed(EVENT + "\n" + recurrence)]
                with self.assertRaisesRegex(ValueError, field):
                    self.refresh(CONFIG)
                self.assertFalse(self.archive.schedules.path("run27").exists())

    def test_reversed_series_starting_before_window_is_not_swapped(self):
        series = EVENT.replace("20260901", "20260831").replace("190000Z", "060000Z")
        self.request.side_effect = [pdf(), feed(series + "\nRRULE:FREQ=DAILY;COUNT=4")]
        with self.assertRaisesRegex(ValueError, "MFX 2026-08-31T07:00:00.*DTEND"):
            self.refresh(CONFIG)

    def test_reject_invalid_archives_without_echoing_values(self):
        self.request.side_effect = [pdf(), feed(EVENT)]
        path = self.refresh(CONFIG)
        schedule = json.loads(path.read_text())
        event = schedule["events"][0]
        label = "MFX 2026-09-01T07:00:00.*"
        with self.assertRaisesRegex(ValidationError, "schema_version"):
            Schedule.model_validate_json(
                json.dumps(schedule | {"schema_version": True})
            )
        for events, message in [
            ([event, event], label + "duplicate event id"),
            ([event | {"id": str(UUID(int=0))}], "UUIDv5"),
            ([event | {"instrument": "cxi"}], label + "instrument"),
            ([event | {"proposal_id": None}], label + "cycle_evidence"),
            ([event | {"quality_flags": ["unknown"]}], "events.0.quality_flags"),
            ([event | {"end": event["start"]}], label + "end must follow"),
            ([event | {"start": "2026-09-01T07:00:00"}], "events.0.start"),
            ([event | {"start": "1600000000"}], "events.0.start"),
            ([event | {"start": "2026-09-01T07:00:00+00:75"}], "events.0.start"),
            ([event | {"start": "0001-01-01T00:00:00+01:00"}], "events.0.start"),
            ([event | {"proposal_id": "private notes"}], "events.0.proposal_id"),
            ([event | {"summary": "private notes"}], "events.0.summary"),
        ]:
            with self.subTest(message=message):
                raw = json.dumps(schedule | {"events": events})
                with self.assertRaisesRegex(ValidationError, message) as error:
                    Schedule.model_validate_json(raw)
                self.assertNotIn("private notes", str(error.exception))


class DiscoveryTests(unittest.TestCase):
    NEXT_PDF = "2027-04/LCLS_Run28_Schedule-v1.pdf"
    # Each run keeps its window's events.
    FEED = (
        (
            "UID:last\nLAST-MODIFIED:20270101T000000Z\nSUMMARY:MFX 1012510\n"
            "DTSTART:20270514T140000Z\nDTEND:20270515T020000Z"
        ),
        (
            "UID:next\nLAST-MODIFIED:20270101T000000Z\nSUMMARY:MFX 1012511\n"
            "DTSTART:20270603T130000Z\nDTEND:20270604T010000Z"
        ),
    )

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.archive = Archive(self.directory)
        self.request = self.enterContext(patch("urllib3.request"))
        self.roster = self.enterContext(patch("sync.fetch_roster"))
        self.archive.active.save(CONFIG)
        shutil.copy(LCLS / "people.json", self.directory)
        # Run 27's grid prints through May 2027.
        last = Grid(
            schema_version=1,
            facility="lcls",
            cycle="run27",
            source=ScheduleSource(schedule=PDF_ROOT + SETTINGS["pdf"]),
            months=[date(2027, 5, 1)],
            slots=[
                GridSlot(
                    beam=Beam.LCLS_NC,
                    shift=Shift.DAY,
                    instrument=Instrument.MFX,
                    endstation=None,
                    proposal_id="1012510",
                    activity=None,
                    first_day=date(2027, 5, 14),
                    last_day=date(2027, 5, 14),
                )
            ],
        )
        self.archive.grids.save(last)

    def page(self, pdf: str) -> HTTPResponse:
        # Sources differ from active.json's, so refreshes must use the page.
        hutches = [(label, f"page-{source}") for label, source in HUTCHES]
        body = schedules_page([PDF_ROOT + pdf], hutches).encode()
        headers = {"Content-Type": "text/html; charset=UTF-8"}
        return HTTPResponse(status=200, headers=headers, body=body)

    def discover(self, today: date, events: tuple[str, ...] = FEED) -> list[str]:
        sheet = Sheet()
        day, _ = sheet.month(date(2027, 6, 1), ["Day", "Night"])
        sheet.bar(day, 3, 3, RED, (3, "1012511"))
        sheet.month(date(2027, 7, 1), ["Day", "Night"])
        sheet.legend({"MFX": RED})
        headers = {"Content-Type": "application/pdf"}
        grid = HTTPResponse(status=200, headers=headers, body=sheet.pdf())

        def respond(method: str, url: str, **options: object) -> HTTPResponse:
            if url == SCHEDULES:
                return self.page(self.NEXT_PDF)
            if url.endswith(".pdf"):
                return grid
            return feed(*events) if "page-mfx" in url else feed()

        self.request.side_effect = respond
        self.roster.return_value = Roster(
            schema_version=1,
            facility="lcls",
            cycle="run28",
            source=ScheduleSource(schedule=PDF_ROOT + self.NEXT_PDF),
            columns=["Prop No", "Spokesperson", "Title", "Inst"],
            entries=[
                RosterEntry(
                    proposal_id="1012511",
                    activity=None,
                    instrument=Instrument.MFX,
                    endstation=None,
                    spokesperson=person("Countess Lovelace"),
                    title="Example",
                )
            ],
        )
        main(self.archive, today)
        return [call.args[1] for call in self.request.call_args_list]

    def schedule(self, cycle: str) -> list[tuple[str | None, CycleEvidence]]:
        schedule = self.archive.schedules.read(cycle)
        return [(event.proposal_id, event.cycle_evidence) for event in schedule.events]

    def test_a_new_run_takes_over_while_the_last_one_finishes(self):
        urls = self.discover(date(2027, 5, 15))
        self.assertEqual(
            self.archive.active.read(),
            ActiveConfig(
                cycle="run28",
                pdf=self.NEXT_PDF,
                start=date(2027, 6, 1),
                end_exclusive=date(2027, 8, 1),
                calendars={
                    name: f"page-{name.lower()}" for name in get_args(CalendarName)
                },
            ),
        )
        # Run 27 reuses its committed grid.
        self.assertEqual(urls[:2], [SCHEDULES, PDF_ROOT + self.NEXT_PDF])
        self.assertEqual(len(urls), 2 + len(HUTCHES))
        self.assertTrue(all("page-" in url for url in urls[2:]))
        pdf_date = CycleEvidence.PDF_DATE
        self.assertEqual(self.schedule("run27"), [("1012510", pdf_date)])
        self.assertEqual(self.schedule("run28"), [("1012511", pdf_date)])
        run27, run28 = self.archive.schedules.all()
        # Run 27 has no roster here.
        self.assertEqual((run27.start_time, run27.end_time), (None, None))
        self.assertEqual(
            (run28.start_time, run28.end_time),
            (
                datetime(2027, 6, 3, 13, tzinfo=UTC),
                datetime(2027, 6, 4, 1, tzinfo=UTC),
            ),
        )
        self.assertEqual(self.archive.rosters.cycles(), ["run28"])
        listed = self.archive.people.read()
        self.assertEqual(
            [
                (p.match, p.roster_names)
                for p in listed.people
                if p.match == IdentityMatch.UNREVIEWED
            ],
            [(IdentityMatch.UNREVIEWED, ["Countess Lovelace"])],
        )

    def test_a_finished_run_stops_refreshing(self):
        urls = self.discover(date(2027, 6, 10))
        self.assertEqual(len(urls), 2 + len(HUTCHES))
        self.assertEqual(self.archive.schedules.cycles(), ["run28"])

    def test_a_shared_month_splits_where_the_new_run_starts(self):
        months = [date(2027, 5, 1), date(2027, 6, 1)]
        run27 = self.archive.grids.read("run27")
        self.archive.grids.save(run27.model_copy(update={"months": months}))
        # Run 28 starts June 3; that morning's small hours are still Run 27's.
        june = (
            (
                "UID:eve\nLAST-MODIFIED:20270101T000000Z\nSUMMARY:MFX in-house\n"
                "DTSTART:20270603T080000Z\nDTEND:20270603T130000Z"
            ),
            (
                "UID:after\nLAST-MODIFIED:20270101T000000Z\nSUMMARY:MFX in-house\n"
                "DTSTART:20270604T130000Z\nDTEND:20270605T010000Z"
            ),
        )
        pdf_date, date_only = CycleEvidence.PDF_DATE, CycleEvidence.DATE_ONLY
        # Run 27 has ended by the second refresh.
        for today in (date(2027, 6, 10), date(2027, 7, 10)):
            with self.subTest(today=today):
                self.discover(today, self.FEED + june)
                self.assertEqual(
                    self.schedule("run27"), [("1012510", pdf_date), (None, date_only)]
                )
                self.assertEqual(
                    self.schedule("run28"), [("1012511", pdf_date), (None, date_only)]
                )

    def test_months_the_grid_skips_are_left_out(self):
        run27 = self.archive.grids.read("run27")
        # May 31's night shift runs into the skipped June.
        days = ("20270601", "20270610", "20270710")
        events = [
            f"UID:{day}\nLAST-MODIFIED:20270101T000000Z\nSUMMARY:MFX\n"
            f"DTSTART:{day}T080000Z\nDTEND:{day}T120000Z"
            for day in days
        ]
        self.request.side_effect = [feed(*events)]
        months = [date(2027, 5, 1), date(2027, 7, 1)]
        run27 = run27.model_copy(update={"months": months})
        refresh(self.archive, {"MFX": "mfx"}, [run27], date(2027, 5, 15))
        schedule = self.archive.schedules.read("run27")
        self.assertEqual([e.local_start.month for e in schedule.events], [6, 7])
        self.assertEqual(schedule.events[0].local_start.day, 1)
        # Run 26 printed the month Run 27 skips.
        run26 = run27.model_copy(
            update={"cycle": "run26", "months": [date(2027, 6, 1)]}
        )
        june = calendar_event(None, local(10, 9, 6), local(10, 13, 6))
        june = june.model_copy(
            update={
                "start": june.start.replace(year=2027),
                "end": june.end.replace(year=2027),
            }
        )
        self.assertEqual(owning_cycle(june, [run26, run27]), "run26")

    def test_the_first_small_hours_go_to_the_run_that_fetches_them(self):
        run27 = Archive().grids.read("run27")
        run27 = run27.model_copy(update={"months": [date(2026, 5, 1)]})
        run28 = run27.model_copy(
            update={"cycle": "run28", "months": [date(2026, 6, 1)]}
        )
        # May 31's night shift, but Run 27's fetch stops at midnight.
        event = calendar_event(None, local(1, 1, 6), local(1, 5, 6))
        self.assertEqual(owning_cycle(event, [run28, run27]), "run28")

    def test_commissioning_starts_a_run(self):
        run27 = Archive().grids.read("run27")
        numbered = next(
            s for s in run27.slots if s.proposal_id and s.beam != Beam.MEV_UED
        )
        june = [date(2026, 6, 1)]

        def slot(day: int, **changes: object) -> GridSlot:
            days = {"first_day": date(2026, 6, day), "last_day": date(2026, 6, day)}
            return numbered.model_copy(update=days | changes)

        older = run27.model_copy(update={"months": june, "slots": [slot(1)]})
        commissioning = slot(8, proposal_id=None, activity="COMM")
        ued = slot(2, beam=Beam.MEV_UED)
        newer = older.model_copy(
            update={"cycle": "run28", "slots": [ued, commissioning, slot(20)]}
        )
        for day, owner in ((5, "run27"), (10, "run28")):
            event = calendar_event(None, local(day, 9, 6), local(day, 13, 6))
            self.assertEqual(owning_cycle(event, [older, newer]), owner)

    def test_a_calendar_moving_to_the_new_run_is_not_lost(self):
        months = [date(2027, 5, 1), date(2027, 6, 1)]
        run27 = self.archive.grids.read("run27")
        run27 = run27.model_copy(update={"months": months})
        (slot,) = run27.slots
        start = {"first_day": date(2027, 6, 3), "last_day": date(2027, 6, 3)}
        run28 = run27.model_copy(
            update={
                "cycle": "run28",
                "months": months[1:],
                "slots": [slot.model_copy(update=start)],
            }
        )

        def renew(*grids: Grid) -> None:
            calendars = {"MFX": "mfx", "XPP": "xpp"}
            refresh(self.archive, calendars, list(grids), date(2027, 5, 15))

        for grids, proposals in (
            ([run27], ["1012510", "1012511"]),
            ([run27, run28], ["1012510"]),
        ):
            self.request.side_effect = [feed(event) for event in self.FEED]
            renew(*grids)
            self.assertEqual([p for p, _ in self.schedule("run27")], proposals)
        self.request.side_effect = [feed(self.FEED[1]) for _ in range(4)]
        renew(run27)
        with self.assertRaisesRegex(ValueError, "run27 has no events left"):
            renew(run27, run28)
        # XPP's May event vanishing is a loss, whatever Run 28 has in June.
        late = self.FEED[0].replace("UID:last", "UID:vanishes")
        self.request.side_effect = [feed(self.FEED[0]), feed(late)]
        renew(run27)
        self.request.side_effect = [feed(self.FEED[0]), feed(self.FEED[1])]
        with self.assertRaisesRegex(ValueError, r"now empty: \['XPP'\]"):
            renew(run27, run28)

    def test_a_move_no_current_run_stores_is_lost(self):
        run27 = self.archive.grids.read("run27")
        july = date(2027, 7, 1)
        (slot,) = run27.slots
        run28 = run27.model_copy(
            update={
                "cycle": "run28",
                "months": [july],
                "slots": [
                    slot.model_copy(update={"first_day": july, "last_day": july})
                ],
            }
        )

        def renew(xpp: str) -> None:
            self.request.side_effect = [feed(self.FEED[0]), feed(xpp)]
            calendars = {"MFX": "mfx", "XPP": "xpp"}
            refresh(self.archive, calendars, [run27, run28], date(2027, 5, 15))

        may = self.FEED[0]
        renew(may)
        # Fetched between the runs, but neither prints June.
        june = may.replace("20270514", "20270614").replace("20270515", "20270615")
        with self.assertRaisesRegex(ValueError, r"now empty: \['XPP'\]"):
            renew(june)

    def test_a_new_run_waits_for_its_first_events(self):
        self.discover(date(2027, 5, 15), self.FEED[:1])
        self.assertEqual(self.schedule("run27"), [("1012510", CycleEvidence.PDF_DATE)])
        self.assertEqual(self.archive.schedules.cycles(), ["run27"])
        self.assertEqual(self.archive.grids.cycles(), ["run27"])
        self.roster.assert_not_called()
        self.assertEqual(self.archive.active.read(), CONFIG)

    def test_an_ended_newest_run_fails(self):
        with self.assertRaisesRegex(ValueError, "No schedule PDF after run28"):
            self.discover(date(2027, 8, 1))

    def test_the_schedules_page_never_goes_back_a_run(self):
        self.request.side_effect = [self.page("2026-07/LCLS_Run26_Schedule-v7.pdf")]
        with self.assertRaisesRegex(ValueError, "lists run26 after run27"):
            main(self.archive, date(2027, 5, 15))
        self.assertEqual(self.request.call_count, 1)
