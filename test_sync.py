import json
import shutil
import tempfile
import unittest
from datetime import date, datetime
from functools import cache
from itertools import pairwise
from pathlib import Path
from typing import get_args
from unittest.mock import patch
from uuid import NAMESPACE_URL, UUID, uuid5

from pydantic import ValidationError
from urllib3 import HTTPResponse

from models import (
    LCLS,
    PACIFIC,
    PDF_ROOT,
    ROOT,
    ActiveConfig,
    Beam,
    CalendarEvent,
    CalendarName,
    CycleEvidence,
    CyclePeriod,
    Grid,
    GridSlot,
    HistoryConfig,
    IdentityMatch,
    Instrument,
    People,
    Roster,
    RosterEntry,
    Schedule,
    ScheduleCycles,
    ScheduleSource,
    Shift,
    schedule_schema,
)
from rosters import person
from sources import SCHEDULES, fetch_grid, save
from sync import (
    Cell,
    build_schedule,
    cycle_config,
    cycle_period,
    event_cells,
    main,
    owning_cycle,
    proposal_id,
    refresh,
    xray_cycles,
)
from test_sources import HUTCHES, RED, Sheet, schedules_page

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


def local(day: int, hour: int, month: int = 9) -> datetime:
    return datetime(2026, month, day, hour, tzinfo=PACIFIC)


def calendar_event(proposal: str | None, start: datetime, end: datetime):
    return CalendarEvent(
        id=uuid5(NAMESPACE_URL, f"{proposal}/{start}"),
        calendar="MFX",
        instrument=Instrument.MFX,
        proposal_id=proposal,
        start=start,
        end=end,
        last_modified=start,
    )


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.request = self.enterContext(patch("sources.urllib3.request"))

    def refresh(self, config: ActiveConfig) -> Path | None:
        grid = fetch_grid(config.cycle, config)
        return refresh(config, self.directory, grid, [])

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
                "timezone": "America/Los_Angeles",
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
DTSTART;TZID=America/Los_Angeles:20261031T180000
DURATION:PT12H""",
                """UID:spring
LAST-MODIFIED:20261001T070000Z
DTSTART;TZID=America/Los_Angeles:20270312T180000
DTEND;TZID=America/Los_Angeles:20270313T060000
RRULE:FREQ=DAILY;COUNT=2
RDATE;VALUE=PERIOD:20270315T010000Z/20270315T030000Z""",
            ),
        ]
        path = self.refresh(CONFIG)
        self.assertEqual(
            [e["end"] for e in json.loads(path.read_bytes())["events"]],
            [
                "2026-11-01T13:00:00+00:00",
                "2027-03-13T14:00:00+00:00",
                "2027-03-14T14:00:00+00:00",
                "2027-03-15T03:00:00+00:00",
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
        grid = self.directory / "grids/run27.json"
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
                feed(EVENT.replace("DTEND:20260901T190000Z", "DURATION:-PT1H")),
                "negative DURATION",
            ),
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
            ValueError, "now empty.*delete lcls/run27.json on main"
        ):
            self.refresh(CONFIG)
        self.assertEqual(path.read_bytes(), previous)
        # Deleting the snapshot accepts the cleared calendar.
        path.unlink()
        self.request.side_effect = [pdf(), feed(instant)]
        self.assertIsNone(self.refresh(CONFIG))

    def test_invalid_recurrence_is_not_silently_reinterpreted(self):
        for recurrence, field in [
            ("RRULE:FREQ=DAILY;COUNT=0", "RRULE"),
            ("RRULE:FREQ=DAILY;INTERVAL=0;COUNT=3", "RRULE"),
            ("RRULE:FREQ=DAILY;COUNT=3;UNTIL=20260902T070000Z", "RRULE"),
            ("RRULE:FREQ=DAILY;UNTIL=20260903T070000", "UNTIL"),
            ("RRULE:FREQ=DAILY;COUNT=3\nEXDATE:20260902T070000", "EXDATE"),
            ("RDATE:20260903T070000", "RDATE"),
            ("RECURRENCE-ID:20260902T070000\nSTATUS:CANCELLED", "RECURRENCE-ID"),
        ]:
            with self.subTest(recurrence=recurrence):
                self.request.side_effect = [pdf(), feed(EVENT + "\n" + recurrence)]
                with self.assertRaisesRegex(ValueError, field):
                    self.refresh(CONFIG)
                self.assertFalse((self.directory / "run27.json").exists())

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

    def test_extract_only_unambiguous_proposals(self):
        for title, expected in [
            ("L-10136 / l10136", "L10136"),
            ("P092", "P092"),
            ("LV30", "LV30"),
            ("MFX 1012510 and 1012511", None),
            ("mfx101251026", None),
            ("Commissioning", None),
        ]:
            with self.subTest(title=title):
                self.assertEqual(proposal_id(title), expected)


class GridEvidenceTests(unittest.TestCase):
    def test_events_take_the_shifts_they_fill(self):
        august, september = date(2026, 8, 31), date(2026, 9, 1)
        day, night = Shift.DAY, Shift.NIGHT
        for start, end, expected in [
            (local(1, 9), local(1, 21), [(september, day)]),
            (local(1, 21), local(2, 9), [(september, night)]),
            (local(1, 6), local(1, 18), [(september, day)]),
            (local(1, 0), local(1, 12), [(august, night), (september, day)]),
            (local(1, 10), local(1, 12), [(september, day)]),
            (local(1, 3), local(1, 4), [(august, night)]),
            (local(1, 20), local(1, 21), [(september, night)]),
        ]:
            with self.subTest(start=start, end=end):
                self.assertEqual(
                    event_cells(calendar_event(None, start, end)),
                    [Cell(*cell) for cell in expected],
                )

    def test_evidence_and_disagreement_follow_the_bars(self):
        def slot(proposal, instrument, shift, first, last=None) -> GridSlot:
            return GridSlot(
                beam=Beam.LCLS_NC,
                shift=shift,
                instrument=instrument,
                endstation=None,
                proposal_id=proposal,
                activity=None,
                first_day=date(2026, 9, first),
                last_day=date(2026, 9, last or first),
            )

        grid = Grid(
            schema_version=1,
            facility="lcls",
            cycle="run27",
            source=ScheduleSource(schedule=PDF_ROOT + SETTINGS["pdf"]),
            months=[date(2026, 9, 1)],
            slots=[
                slot("1012510", Instrument.MFX, Shift.DAY, 1, 2),
                slot("1012510", Instrument.CXI, Shift.NIGHT, 3),
                slot("1012511", Instrument.CXI, Shift.NIGHT, 5),
                slot("1012512", None, Shift.DAY, 7),
            ],
        )
        cases = [
            ("1012510", local(1, 9), local(1, 21), "pdf_date", []),
            # The CXI bar on its shift decides.
            ("1012510", local(3, 21), local(4, 9), "pdf_date", ["grid_disagreement"]),
            ("1012510", local(4, 9), local(4, 21), "pdf_proposal", []),
            ("1012511", local(5, 21), local(6, 9), "pdf_date", ["grid_disagreement"]),
            # Off its shifts, all its bars decide.
            ("1012511", local(8, 9), local(8, 21), "pdf_proposal", ["grid_disagreement"]),
            ("1012512", local(7, 9), local(7, 21), "pdf_date", []),
            ("1019999", local(10, 9), local(10, 21), "date_only", []),
            (None, local(11, 9), local(11, 21), "date_only", []),
        ]  # fmt: skip
        events = [calendar_event(*case[:3]) for case in cases]
        schedule = build_schedule("run27", grid, events)
        self.assertEqual(
            [(e.cycle_evidence, e.quality_flags) for e in schedule.events],
            [(evidence, flags) for *_, evidence, flags in cases],
        )


class CyclePeriodTests(unittest.TestCase):
    def period(
        self, slots, events, roster=frozenset({"1012510", "1012511"})
    ) -> tuple[datetime | None, datetime | None]:
        grid = Grid(
            schema_version=1,
            facility="lcls",
            cycle="run27",
            source=ScheduleSource(schedule=PDF_ROOT + SETTINGS["pdf"]),
            months=[date(2026, month, 1) for month in (9, 10, 11)],
            slots=[
                GridSlot(
                    beam=Beam.LCLS_NC,
                    shift=shift,
                    instrument=Instrument.MFX,
                    endstation=None,
                    proposal_id=proposal,
                    activity=None,
                    first_day=first,
                    last_day=last,
                )
                for proposal, shift, first, last in slots
            ],
        )
        schedule = build_schedule(
            "run27", grid, [calendar_event(*event) for event in events]
        )
        period = cycle_period(schedule, grid, set(roster))
        return period.start_time, period.end_time

    def test_cycle_spans_the_shifts_the_grid_and_a_calendar_agree_on(self):
        day, night = Shift.DAY, Shift.NIGHT
        slots = [
            ("1012510", day, date(2026, 9, 3), date(2026, 9, 4)),
            ("1012511", night, date(2026, 9, 5), date(2026, 9, 5)),
            ("1019999", day, date(2026, 9, 8), date(2026, 9, 8)),
        ]
        events = [
            # Off its bars, a setup day does not count.
            ("1012510", local(2, 6), local(2, 18)),
            # Short events still open the whole shift.
            ("1012510", local(3, 7), local(3, 9)),
            ("1012510", local(4, 6), local(4, 18)),
            ("1012511", local(5, 18), local(6, 6)),
            # Spills into September 6's day, where no bar is.
            ("1012511", local(6, 4), local(6, 16)),
            ("1019999", local(8, 6), local(8, 18)),
            (None, local(9, 6), local(9, 18)),
        ]
        self.assertEqual(self.period(slots, events), (local(3, 6), local(6, 6)))
        self.assertEqual(self.period(slots, events, set()), (None, None))

    def test_only_full_shifts_set_the_shift_times(self):
        slots = [("1012510", Shift.DAY, date(2026, 9, 1), date(2026, 9, 3))]
        full = ("1012510", local(1, 6), local(1, 18))
        partial = [("1012510", local(day, 8), local(day, 10)) for day in (2, 3)]
        self.assertEqual(
            self.period(slots, [full, *partial]), (local(1, 6), local(3, 18))
        )
        self.assertEqual(self.period(slots, partial), (None, None))

    def test_each_end_uses_the_shift_times_of_its_month(self):
        slots = [
            ("1012510", Shift.DAY, date(2026, 9, 1), date(2026, 9, 1)),
            ("1012511", Shift.NIGHT, date(2026, 11, 30), date(2026, 11, 30)),
        ]
        events = [
            ("1012510", local(1, 9), local(1, 21)),
            ("1012511", local(30, 18, month=11), local(1, 6, month=12)),
        ]
        self.assertEqual(
            self.period(slots, events), (local(1, 9), local(1, 6, month=12))
        )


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
        self.request = self.enterContext(patch("sources.urllib3.request"))
        self.roster = self.enterContext(patch("sync.fetch_roster"))
        for name in ("grids", "rosters", "xray"):
            (self.directory / name).mkdir()
        save(self.directory / "active.json", CONFIG)
        shutil.copy(LCLS / "people.json", self.directory)
        cycles = ScheduleCycles(name="X-ray", cycles=[CyclePeriod(name="run27")])
        save(self.directory / "xray/cycles.json", cycles)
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
        save(self.directory / "grids/run27.json", last)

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
        main(self.directory, today)
        return [call.args[1] for call in self.request.call_args_list]

    def schedule(self, cycle: str) -> list[tuple[str | None, CycleEvidence]]:
        path = self.directory / f"{cycle}.json"
        schedule = Schedule.model_validate_json(path.read_bytes())
        return [(event.proposal_id, event.cycle_evidence) for event in schedule.events]

    def test_a_new_run_takes_over_while_the_last_one_finishes(self):
        urls = self.discover(date(2027, 5, 15))
        active = ActiveConfig.model_validate_json(
            (self.directory / "active.json").read_bytes()
        )
        self.assertEqual(
            active,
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
        self.assertEqual(len(urls), 2 + 2 * len(HUTCHES))
        self.assertTrue(all("page-" in url for url in urls[2:]))
        pdf_date = CycleEvidence.PDF_DATE
        self.assertEqual(self.schedule("run27"), [("1012510", pdf_date)])
        self.assertEqual(self.schedule("run28"), [("1012511", pdf_date)])
        cycles = ScheduleCycles.model_validate_json(
            (self.directory / "xray/cycles.json").read_bytes()
        )
        self.assertEqual([cycle.name for cycle in cycles.cycles], ["run27", "run28"])
        self.assertTrue((self.directory / "rosters/run28.json").exists())
        listed = People.model_validate_json(
            (self.directory / "people.json").read_bytes()
        )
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
        self.assertFalse((self.directory / "run27.json").exists())

    def test_a_shared_month_splits_where_the_new_run_starts(self):
        path = self.directory / "grids/run27.json"
        months = [date(2027, 5, 1), date(2027, 6, 1)]
        run27 = Grid.model_validate_json(path.read_bytes())
        save(path, run27.model_copy(update={"months": months}))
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
        path = self.directory / "grids/run27.json"
        run27 = Grid.model_validate_json(path.read_bytes())
        # May 31's night shift runs into the skipped June.
        starts = ("20270601T080000Z", "20270610T160000Z", "20270710T160000Z")
        events = [
            f"UID:{start}\nLAST-MODIFIED:20270101T000000Z\nSUMMARY:MFX\n"
            f"DTSTART:{start}\nDURATION:PT4H"
            for start in starts
        ]
        self.request.side_effect = [feed(*events)]
        months = [date(2027, 5, 1), date(2027, 7, 1)]
        run27 = run27.model_copy(update={"months": months})
        config = cycle_config(run27, {"MFX": "mfx"})
        path = refresh(config, self.directory, run27, [])
        schedule = Schedule.model_validate_json(path.read_bytes())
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
        self.assertEqual(owning_cycle(june, run26, [run27]), "run26")

    def test_the_first_small_hours_go_to_the_run_that_fetches_them(self):
        run27 = Grid.model_validate_json((LCLS / "grids/run27.json").read_bytes())
        run27 = run27.model_copy(update={"months": [date(2026, 5, 1)]})
        run28 = run27.model_copy(
            update={"cycle": "run28", "months": [date(2026, 6, 1)]}
        )
        # May 31's night shift, but Run 27's fetch stops at midnight.
        event = calendar_event(None, local(1, 1, 6), local(1, 5, 6))
        self.assertEqual(owning_cycle(event, run28, [run27]), "run28")

    def test_commissioning_starts_a_run(self):
        run27 = Grid.model_validate_json((LCLS / "grids/run27.json").read_bytes())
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
            self.assertEqual(owning_cycle(event, older, [newer]), owner)

    def test_a_calendar_moving_to_the_new_run_is_not_lost(self):
        path = self.directory / "grids/run27.json"
        months = [date(2027, 5, 1), date(2027, 6, 1)]
        run27 = Grid.model_validate_json(path.read_bytes())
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
        config = cycle_config(run27, {"MFX": "mfx", "XPP": "xpp"})
        for others, proposals in (
            ([], ["1012510", "1012511"]),
            ([run28], ["1012510"]),
        ):
            self.request.side_effect = [feed(event) for event in self.FEED]
            refresh(config, self.directory, run27, others)
            self.assertEqual([p for p, _ in self.schedule("run27")], proposals)
        self.request.side_effect = [feed(self.FEED[1]) for _ in range(4)]
        refresh(config, self.directory, run27, [])
        with self.assertRaisesRegex(ValueError, "run27 has no events left"):
            refresh(config, self.directory, run27, [run28])
        # XPP's May event vanishing is a loss, whatever Run 28 has in June.
        late = self.FEED[0].replace("UID:last", "UID:vanishes")
        self.request.side_effect = [feed(self.FEED[0]), feed(late)]
        refresh(config, self.directory, run27, [run28])
        self.request.side_effect = [feed(self.FEED[0]), feed(self.FEED[1])]
        with self.assertRaisesRegex(ValueError, r"now empty: \['XPP'\]"):
            refresh(config, self.directory, run27, [run28])

    def test_a_new_run_waits_for_its_first_events(self):
        self.discover(date(2027, 5, 15), self.FEED[:1])
        self.assertEqual(self.schedule("run27"), [("1012510", CycleEvidence.PDF_DATE)])
        self.assertFalse((self.directory / "run28.json").exists())
        self.assertFalse((self.directory / "grids/run28.json").exists())
        self.roster.assert_not_called()
        active = (self.directory / "active.json").read_bytes()
        self.assertEqual(ActiveConfig.model_validate_json(active), CONFIG)
        cycles = ScheduleCycles.model_validate_json(
            (self.directory / "xray/cycles.json").read_bytes()
        )
        self.assertEqual([cycle.name for cycle in cycles.cycles], ["run27"])

    def test_an_ended_newest_run_fails(self):
        with self.assertRaisesRegex(ValueError, "No schedule PDF after run28"):
            self.discover(date(2027, 8, 1))

    def test_the_schedules_page_never_goes_back_a_run(self):
        self.request.side_effect = [self.page("2026-07/LCLS_Run26_Schedule-v7.pdf")]
        with self.assertRaisesRegex(ValueError, "lists run26 after run27"):
            main(self.directory, date(2027, 5, 15))
        self.assertEqual(self.request.call_count, 1)


class RepositoryTests(unittest.TestCase):
    def test_schema_matches_published_model(self):
        self.assertEqual(
            json.loads((ROOT / "schemas/schedule.json").read_text()), schedule_schema()
        )
        self.assertEqual(
            json.loads((ROOT / "schemas/cycles.json").read_text()),
            schedule_schema(ScheduleCycles),
        )
        self.assertEqual(
            json.loads((ROOT / "schemas/roster.json").read_text()),
            schedule_schema(Roster),
        )
        self.assertEqual(
            json.loads((ROOT / "schemas/grid.json").read_text()),
            schedule_schema(Grid),
        )
        self.assertEqual(
            json.loads((ROOT / "schemas/people.json").read_text()),
            schedule_schema(People),
        )

    def test_cycles_can_have_partial_dates(self):
        ScheduleCycles.model_validate_json(
            json.dumps(
                {
                    "name": "Example",
                    "cycles": [
                        {"name": "run1", "start_time": "2026-01-01T00:00:00Z"},
                        {"name": "run2", "end_time": "2026-02-01T00:00:00Z"},
                    ],
                }
            )
        )

    def test_invalid_cycles(self):
        start = "2026-01-01T00:00:00Z"
        for cycles in [
            [{"name": "run1"}, {"name": "run1", "start_time": start}],
            [{"name": "run1", "start_time": start, "end_time": start}],
            [{"name": "run1", "start_time": start, "end_time": "2025-12-31T23:00:00Z"}],
            [{"name": "run1", "start_time": "2026-01-01"}],
        ]:
            with self.subTest(cycles=cycles), self.assertRaises(ValidationError):
                ScheduleCycles.model_validate_json(
                    json.dumps({"name": "Example", "cycles": cycles})
                )

    def test_repository_config(self):
        active = ActiveConfig.model_validate_json((LCLS / "active.json").read_bytes())
        history = HistoryConfig.model_validate_json(
            (LCLS / "history.json").read_bytes()
        )
        self.assertLessEqual(history.end_exclusive, active.start)
        self.assertNotIn(active.cycle, history.cycles)
        xray = ScheduleCycles.model_validate_json(
            (LCLS / "xray/cycles.json").read_bytes()
        )
        ScheduleCycles.model_validate_json((LCLS / "mev-ued/cycles.json").read_bytes())
        names = {cycle.name for cycle in xray.cycles}
        self.assertIn(active.cycle, names)
        self.assertLessEqual(set(history.cycles), names)
        self.assertLessEqual({p.stem for p in LCLS.glob("run*.json")}, names)

    def test_invalid_refresh_settings(self):
        for change in [
            {"cycle": "../run27"},
            {"pdf": "../example.pdf"},
            {"start": SETTINGS["end_exclusive"]},
            {"calendars": {"unknown": "a"}},
            {"calendars": {"MFX": "a", "CXI": "a"}},
            {"unexpected": 1},
        ]:
            with self.subTest(change=change), self.assertRaises(ValidationError):
                ActiveConfig.model_validate_json(json.dumps(SETTINGS | change))

    def test_committed_evidence_follows_committed_grids(self):
        history = HistoryConfig.model_validate_json(
            (LCLS / "history.json").read_bytes()
        )
        paths = sorted(LCLS.glob("run*.json"))
        for path in paths:
            with self.subTest(path=path.name):
                schedule = Schedule.model_validate_json(path.read_bytes())
                grid = Grid.model_validate_json(
                    (LCLS / "grids" / path.name).read_bytes()
                )
                self.assertEqual(
                    (grid.cycle, grid.source), (schedule.cycle, schedule.source)
                )
                events = [
                    CalendarEvent.model_validate(
                        event.model_dump(exclude={"cycle_evidence", "quality_flags"})
                    )
                    for event in schedule.events
                ]
                rebuilt = build_schedule(schedule.cycle, grid, events)
                self.assertEqual(
                    [(e.cycle_evidence, e.quality_flags) for e in schedule.events],
                    [
                        (
                            e.cycle_evidence,
                            e.quality_flags + history.instrument_flags.get(e.id, []),
                        )
                        for e in rebuilt.events
                    ],
                )

    def test_committed_cycle_dates_follow_schedules_and_rosters(self):
        committed = ScheduleCycles.model_validate_json(
            (LCLS / "xray/cycles.json").read_bytes()
        )
        self.assertEqual(committed, xray_cycles(LCLS))
        dated = [cycle for cycle in committed.cycles if cycle.start_time]
        self.assertGreaterEqual(len(dated), 16)
        for earlier, later in pairwise(dated):
            with self.subTest(cycle=later.name):
                self.assertLessEqual(earlier.end_time, later.start_time)

    def test_archived_schedules(self):
        paths = list(LCLS.glob("run*.json"))
        if not paths:
            self.skipTest("No accepted cycles yet")
        for path in paths:
            with self.subTest(path=path):
                schedule = Schedule.model_validate_json(path.read_bytes())
                self.assertEqual(schedule.cycle, path.stem)
