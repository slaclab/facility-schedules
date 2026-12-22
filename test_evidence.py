import unittest
from datetime import date, datetime
from uuid import NAMESPACE_URL, uuid5

from pydantic import ValidationError

from evidence import Cell, build_schedule, event_cells, set_dates
from models import (
    PACIFIC,
    PDF_ROOT,
    Beam,
    CalendarEvent,
    Grid,
    GridSlot,
    Instrument,
    Roster,
    RosterEntry,
    ScheduleSource,
    Shift,
)

PDF_URL = PDF_ROOT + "2026-11/example.pdf"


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
            source=ScheduleSource(schedule=PDF_URL),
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
        schedule = build_schedule(grid, events)
        self.assertEqual(
            [(e.cycle_evidence, e.quality_flags) for e in schedule.events],
            [(evidence, flags) for *_, evidence, flags in cases],
        )


class CyclePeriodTests(unittest.TestCase):
    def period(
        self,
        slots,
        events,
        roster=frozenset({"1012510", "1012511"}),
        cycle="run27",
    ) -> tuple[datetime | None, datetime | None]:
        grid = Grid(
            schema_version=1,
            facility="lcls",
            cycle=cycle,
            source=ScheduleSource(schedule=PDF_URL),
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
        schedule = build_schedule(grid, [calendar_event(*event) for event in events])
        entries = [
            RosterEntry(
                proposal_id=proposal,
                activity=None,
                instrument=Instrument.MFX,
                endstation=None,
                spokesperson=None,
                title="",
            )
            for proposal in sorted(roster)
        ]
        printed = Roster(
            schema_version=1,
            facility="lcls",
            cycle=cycle,
            source=grid.source,
            columns=["Prop No", "Spokesperson", "Title", "Inst"],
            entries=entries,
        )
        set_dates(schedule, grid, printed)
        return schedule.start_time, schedule.end_time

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
        self.assertEqual(self.period(slots, events, {"1000000"}), (None, None))

    def test_a_run_older_than_the_calendars_spans_its_grid(self):
        slots = [
            ("1019999", Shift.DAY, date(2026, 9, 1), date(2026, 9, 1)),
            ("1012510", Shift.DAY, date(2026, 9, 3), date(2026, 9, 7)),
            ("1012511", Shift.NIGHT, date(2026, 9, 4), date(2026, 9, 7)),
        ]
        self.assertEqual(
            self.period(slots, [], cycle="run11"), (local(1, 9), local(8, 9))
        )
        # Run 1 worked 08:00 to 16:00, and nights to 08:00.
        self.assertEqual(
            self.period(slots[:1], [], cycle="run1"), (local(1, 8), local(1, 16))
        )
        with self.assertRaisesRegex(ValidationError, "run27: no events"):
            self.period(slots, [])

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
